"""WSGI ingress for the App. It never receives a model key or a GitHub App private key."""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from http import HTTPStatus

from .access import Ticket, allowed, from_event, valid_name
from .transport import GitHub, ReviewError

MAX_EVENT = 2_000_000
JOB_TTL = 15 * 60
REPLAY_WINDOW = 7 * 86400
JOB = re.compile("[0-9a-f]{48}")


def authentic(secret, body, header):
    expected = "sha256=" + hmac.digest(secret, body, "sha256").hex()
    return hmac.compare_digest(expected.encode(), header.encode())


class Inbox:
    """Commit before dispatch so even an immediate runner can claim its job."""

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                job TEXT PRIMARY KEY, delivery TEXT UNIQUE NOT NULL, digest TEXT UNIQUE NOT NULL,
                issued INTEGER NOT NULL, ticket TEXT
            )""")

    def enqueue(self, delivery, digest, ticket):
        now = int(time.time())
        job = secrets.token_hex(24)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM receipts WHERE issued <= ?", (now - REPLAY_WINDOW,))
            db.execute(
                "UPDATE receipts SET ticket = NULL WHERE ticket IS NOT NULL AND issued <= ?",
                (now - JOB_TTL,),
            )
            inserted = db.execute(
                "INSERT OR IGNORE INTO receipts VALUES (?, ?, ?, ?, ?)",
                (job, delivery, digest, now, json.dumps(ticket.fields())),
            )
            return job if inserted.rowcount else None

    def release(self, job):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM receipts WHERE job = ? AND ticket IS NOT NULL", (job,))

    def take(self, job):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT ticket FROM receipts WHERE job = ? AND ticket IS NOT NULL AND issued > ?",
                (job, int(time.time()) - JOB_TTL),
            ).fetchone()
            if not row:
                return None
            db.execute("UPDATE receipts SET ticket = NULL WHERE job = ?", (job,))
            return Ticket(**json.loads(row[0]))


class Relay:
    def __init__(self, config, *, controller=None):
        self.secret = config["WEBHOOK_SECRET"].encode()
        self.bearer = config["CLAIM_SECRET"].encode()
        target = config["CONTROL_REPOSITORY"]
        if (
            min(len(self.secret), len(self.bearer)) < 32
            or self.secret == self.bearer
            or not valid_name(target)
        ):
            raise ValueError("Configure independent relay secrets and a controller repository")
        self.access = config["REVIEW_ACCESS_FILE"]
        self.inbox = Inbox(config["REVIEW_INBOX"])
        self.controller = (
            controller if controller is not None else GitHub(config["DISPATCH_TOKEN"], target)
        )

    def webhook(self, env, body):
        if not authentic(self.secret, body, env.get("HTTP_X_HUB_SIGNATURE_256", "")):
            return 401, None
        event = env.get("HTTP_X_GITHUB_EVENT")
        if event not in {"issue_comment", "pull_request"}:
            return 204, None
        delivery = env.get("HTTP_X_GITHUB_DELIVERY", "")
        if not re.fullmatch(r"[0-9a-fA-F-]{32,36}", delivery):
            return 400, None
        try:
            ticket = from_event(event, json.loads(body))
        except (ValueError, KeyError, TypeError, AttributeError):
            return 400, None
        if not ticket or not allowed(ticket, self.access):
            return 204, None
        job = self.inbox.enqueue(delivery, hashlib.sha256(body).hexdigest(), ticket)
        if not job:
            return 204, None
        try:
            self.controller.write(
                "POST",
                "/actions/workflows/review-pilot.yml/dispatches",
                {"ref": "main", "inputs": {"job": job, "group": ticket.group}},
                timeout=5,
            )
        except ReviewError:
            self.inbox.release(job)
            return 502, None
        return 202, None

    def claim(self, env, body):
        if not hmac.compare_digest(
            b"Bearer " + self.bearer, env.get("HTTP_AUTHORIZATION", "").encode()
        ):
            return 401, None
        try:
            job = json.loads(body)["job"]
            if not JOB.fullmatch(job):
                return 400, None
        except (ValueError, KeyError, TypeError):
            return 400, None
        ticket = self.inbox.take(job)
        if not ticket or not allowed(ticket, self.access):
            return 410, None
        return 200, ticket.fields()

    def handle(self, env):
        if env["REQUEST_METHOD"] != "POST":
            return 405, None
        path = env["PATH_INFO"]
        if path not in ("/webhook", "/claim"):
            return 404, None
        try:
            size = int(env.get("CONTENT_LENGTH") or 0)
        except ValueError:
            return 400, None
        if not 0 < size <= (MAX_EVENT if path == "/webhook" else 1024):
            return 413, None
        body = env["wsgi.input"].read(size)
        if len(body) != size:
            return 400, None
        return (self.webhook if path == "/webhook" else self.claim)(env, body)

    def __call__(self, env, start_response):
        try:
            code, data = self.handle(env)
        except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError, RecursionError):
            code, data = 503, None
        body = json.dumps(data).encode() if data else b""
        headers = [("Cache-Control", "no-store")]
        if code != 204:
            headers += [("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
        start_response(f"{code} {HTTPStatus(code).phrase}", headers)
        return [body]


def create_app():
    return Relay(os.environ)
