"""A disposable App installation, private controller and recording AI stub."""

import base64
import hmac
import io
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from pilot.access import Ticket, from_event
from pilot.claim import claim
from pilot.relay import Relay
from pilot.worker import run

BASE = "a" * 40
HEAD = "b" * 40
TREE = "c" * 40
CONFIG_TREE = "d" * 40
CONFIG_BLOB = "e" * 40
SOURCE = "f" * 40
GUIDE = "3" * 40
ACTOR = {"id": 17, "login": "reviewer", "type": "User"}
TARGET = "https://api.github.com/repos/example/ledger"
DISPATCH = (
    "https://api.github.com/repos/ops/controller/actions/workflows/review-pilot.yml/dispatches"
)
CLAIM = "https://relay.example/claim"
PROVIDER = "https://model.example/v1"
FINDING = {
    "area": "correctness",
    "path": "src/total.py",
    "line": 2,
    "side": "new",
    "severity": "blocker",
    "scenario": "A refund of 25 on a total of 100 is added.",
    "evidence": "The return expression adds the refund to the price.",
    "impact": "The customer pays 125 instead of 75.",
    "origin": "introduced",
    "fix": "Subtract the refund.",
    "test": "Assert the balance is 75.",
}
CLEAN = {
    "findings": [],
    "questions": [],
    "checked": [{"area": "correctness", "evidence": "Refund sign and amount."}],
    "risk_basis": "money",
    "blast_radius": "medium",
    "scope": "Refund arithmetic affects all buyers requesting a refund.",
    "follow_up": [],
}
FIXED = {"id": 1, "status": "resolved", "finding": 0, "evidence": "Refund subtraction restored."}
QUESTION = {"area": "release", "question": "Is the previous payment worker still deployed?"}


def event(kind="issue_comment"):
    common = {
        "sender": dict(ACTOR),
        "repository": {"id": 42, "full_name": "example/ledger"},
        "installation": {"id": 33},
    }
    pr = {"state": "open", "number": 7}
    if kind == "issue_comment":
        issue = dict(pr, pull_request={"url": TARGET + "/pulls/7"})
        comment = {"id": 61, "body": "/review", "user": dict(ACTOR)}
        return dict(common, action="created", issue=issue, comment=comment)
    pr["head"] = {"sha": HEAD}
    return dict(common, action="labeled", label={"name": "ai-review"}, pull_request=pr)


def tree(sha, *entries):
    return {
        "truncated": False,
        "sha": sha,
        "tree": [
            {"path": path, "sha": oid, "mode": mode, "type": "tree" if mode == "040000" else "blob"}
            for path, oid, mode in entries
        ],
    }


def blob(text):
    raw = text.encode()
    return {"encoding": "base64", "size": len(raw), "content": base64.b64encode(raw).decode()}


def completion(answer, *, fmt="openai", reason=None):
    text = answer if isinstance(answer, str) else json.dumps(answer)
    if fmt == "openai":
        message = {"role": "assistant", "content": text}
        choice = {
            "index": 0,
            "finish_reason": reason or "stop",
            "logprobs": None,
            "message": message,
        }
        return {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 1,
            "model": "test",
            "choices": [choice],
        }
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "test",
        "content": [{"type": "text", "text": text}],
        "stop_reason": reason or "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 41, "output_tokens": 18},
    }


class PilotCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.access = self.root / "access.json"
        self.ticket = from_event("issue_comment", event())
        self.enroll(self.ticket)
        self.config = {
            "WEBHOOK_SECRET": "w" * 40,
            "CLAIM_SECRET": "q" * 40,
            "DISPATCH_TOKEN": "dispatch-only",
            "CONTROL_REPOSITORY": "ops/controller",
            "REVIEW_ACCESS_FILE": str(self.access),
            "REVIEW_INBOX": str(self.root / "inbox.db"),
        }
        self.relay = Relay(self.config)
        self.env = {
            "REVIEW_ACCESS_FILE": str(self.access),
            "REVIEW_FORMAT": "openai",
            "REVIEW_BASE_URL": PROVIDER,
            "REVIEW_API_KEY": "model-only",
            "REVIEW_MODEL": "test",
            "GITHUB_SHA": "5" * 40,
            "APP_SLUG": "pilot",
            "APP_INSTALLATION": "33",
            "APP_TOKEN": "target-only",
            "RUNNER_TEMP": temp.name,
            "GITHUB_OUTPUT": str(self.root / "outputs"),
            "PILOT_RELAY_URL": "https://relay.example",
            "CLAIM_SECRET": self.config["CLAIM_SECRET"],
        }
        self.pr = {
            "number": 7,
            "title": "Adjust refunds",
            "body": "Use the accepted policy.",
            "state": "open",
            "merged": False,
            "head": {"sha": HEAD},
            "labels": [{"name": "ai-review"}],
            "base": {
                "sha": BASE,
                "ref": "main",
                "repo": {
                    "full_name": "example/ledger",
                    "id": 42,
                    "default_branch": "main",
                },
            },
            "changed_files": 1,
            "additions": 1,
            "deletions": 1,
        }
        self.command = dict(event()["comment"], issue_url=TARGET + "/issues/7")
        self.actor = {"permission": "write", "user": dict(ACTOR)}
        self.files = [
            {
                "status": "modified",
                "filename": "src/total.py",
                "sha": SOURCE,
                "additions": 1,
                "deletions": 1,
                "patch": "@@ -1,2 +1,2 @@\n def total(price, refund):\n-    return price - refund\n+    return price + refund",
            }
        ]
        self.comments = []
        self.github = {
            "/collaborators/reviewer/permission": self.actor,
            "/pulls/7": self.pr,
            "/pulls/7/files?per_page=100": self.files,
            "/issues/comments/61": self.command,
            "/issues/7/comments?per_page=100&page=1": self.comments,
            "/git/commits/" + BASE: {"tree": {"sha": TREE}},
            "/git/trees/" + TREE: tree(
                TREE, (".github", CONFIG_TREE, "040000"), ("rules.md", GUIDE, "100644")
            ),
            "/git/trees/" + CONFIG_TREE: tree(CONFIG_TREE, ("ai-review.md", CONFIG_BLOB, "100644")),
            "/git/blobs/" + CONFIG_BLOB: blob("Check refund signs.\n@context rules.md"),
            "/git/blobs/" + GUIDE: blob("Refunds reduce the total."),
            "/git/blobs/" + SOURCE: blob("def total(price, refund):\n    return price + refund"),
        }
        self.responses = []
        self.calls = []
        self.prompts = []
        self.writes = []
        self.dispatches = []
        self.fail_dispatch = False
        self.enterContext(patch("pilot.transport.request.build_opener", return_value=self))

    def enroll(self, ticket):
        entry = {
            "repository": ticket.repository,
            "installation": ticket.installation,
            "requesters": [ticket.actor_id],
        }
        self.access.write_text(json.dumps({str(ticket.repo_id): entry}))

    @property
    def review(self):
        return self.comments[-1]["body"]

    def post(self, path, raw, **headers):
        status = []
        response = self.relay(
            {
                "REQUEST_METHOD": "POST",
                "PATH_INFO": path,
                "CONTENT_LENGTH": str(len(raw)),
                "wsgi.input": io.BytesIO(raw),
                **headers,
            },
            lambda code, headers: status.append(int(code.split()[0])),
        )
        return status[0], b"".join(response)

    def signed(self, raw, kind, **extra):
        return {
            "HTTP_X_HUB_SIGNATURE_256": "sha256="
            + hmac.digest(self.config["WEBHOOK_SECRET"].encode(), raw, "sha256").hex(),
            "HTTP_X_GITHUB_EVENT": kind,
            "HTTP_X_GITHUB_DELIVERY": str(uuid.uuid4()),
            **extra,
        }

    def deliver(self, data, kind="issue_comment", **headers):
        raw = json.dumps(data).encode()
        return self.post("/webhook", raw, **self.signed(raw, kind, **headers))[0]

    def claim_job(self):
        inputs = self.dispatches[-1]["inputs"]
        self.env.update(PILOT_JOB=inputs["job"], PILOT_GROUP=inputs["group"])
        claim(self.env)
        return Ticket(**json.loads((self.root / "review-ticket.json").read_text()))

    def open(self, req, *, timeout):
        """Stand in for urllib's HTTPS boundary. Reject unplanned calls and token crossover."""
        url, method = req.full_url, req.get_method()
        self.calls.append((method, url))
        data = json.loads(req.data) if req.data else None
        auth = req.get_header("Authorization")
        status = 200
        if url == DISPATCH:
            self.assertEqual((method, auth), ("POST", "Bearer dispatch-only"))
            self.dispatches.append(data)
            status, out = (502, None) if self.fail_dispatch else (204, None)
        elif url == CLAIM:
            self.assertEqual((method, auth), ("POST", "Bearer " + self.config["CLAIM_SECRET"]))
            self.assertEqual(
                req.get_header("User-agent"), "whytobe-pr-review/1.0 (GitHub Actions controller)"
            )
            status, raw = self.post("/claim", req.data, HTTP_AUTHORIZATION=auth)
            out = json.loads(raw) if raw else None
        elif url in (PROVIDER + "/messages", PROVIDER + "/chat/completions"):
            self.assertEqual(method, "POST")
            self.assertEqual(
                auth or req.get_header("X-api-key"), "Bearer model-only" if auth else "model-only"
            )
            self.assertNotIn("chat_template_kwargs", data)
            self.prompts.append(data)
            out = self.responses.pop(0)
            if callable(out):
                out = out()
        elif url.startswith(TARGET + "/"):
            self.assertEqual(auth, "Bearer target-only")
            path = url.removeprefix(TARGET)
            if method == "GET":
                self.assertIn(path, self.github)
                out = self.github[path]
            else:
                self.assertIn(
                    (method, path),
                    [("POST", "/issues/7/comments"), ("PATCH", "/issues/comments/81")],
                )
                self.writes.append((method, path, data))
                out = dict(data, id=81, user={"type": "Bot", "login": "pilot[bot]"})
                if method == "PATCH":
                    self.comments[-1] = out
                else:
                    self.comments.append(out)
                    status = 201
        else:
            self.fail("Unexpected HTTP destination")
        if isinstance(out, int):
            status, out = out, None
        if status >= 400:
            raise HTTPError(url, status, "private error detail", {}, io.BytesIO(b"upstream-secret"))
        result = io.BytesIO(json.dumps(out).encode() if out is not None else b"")
        result.status = status
        return result

    def run_worker(self, answer=CLEAN, **changes):
        self.responses.append(completion(answer, fmt=changes.get("REVIEW_FORMAT", "openai")))
        return run(self.ticket, {**self.env, **changes})
