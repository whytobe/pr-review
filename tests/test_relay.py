import json
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch
from urllib.request import Request, build_opener
from wsgiref.simple_server import WSGIRequestHandler, make_server

from pilot.access import Ticket, from_event
from pilot.claim import claim
from pilot.relay import JOB_TTL, Relay, authentic
from pilot.transport import RequestError, ReviewError

from .support import HEAD, PilotCase, event


class RelayTests(PilotCase):
    def test_claim_checks_independent_enrollment_before_exposing_app_inputs(self):
        self.assertEqual(self.deliver(event()), 202)
        revoked = self.root / "controller.json"
        revoked.write_text("{}")
        self.env["REVIEW_ACCESS_FILE"] = str(revoked)
        with self.assertRaisesRegex(ReviewError, "controller enrollment"):
            self.claim_job()
        self.assertFalse((self.root / "outputs").exists())
        self.assertFalse((self.root / "review-ticket.json").exists())

    def test_short_lived_dispatch_adapter_needs_no_static_token(self):
        config = dict(self.config)
        del config["DISPATCH_TOKEN"]
        controller = self.relay.controller
        self.relay = Relay(config, controller=controller)
        self.assertIs(self.relay.controller, controller)
        self.assertEqual(self.deliver(event()), 202)

    def test_github_published_hmac_vector(self):
        # https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries
        signature = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
        self.assertTrue(authentic(b"It's a Secret to Everybody", b"Hello, World!", signature))
        self.assertFalse(authentic(b"It's a Secret to Everybody", b"Hello, World?", signature))

    def test_real_http_client_and_wsgi_server_receive_the_signed_event(self):
        class Quiet(WSGIRequestHandler):
            def log_message(self, *args):
                pass

        with make_server("127.0.0.1", 0, self.relay, handler_class=Quiet) as server:
            raw = json.dumps(event()).encode()
            headers = {
                name[5:].replace("_", "-"): value
                for name, value in self.signed(raw, "issue_comment").items()
            }
            req = Request(f"http://127.0.0.1:{server.server_port}/webhook", raw, headers)
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            with build_opener().open(req, timeout=3) as result:
                self.assertEqual(result.status, 202)
            thread.join(3)
        self.assertEqual(len(self.dispatches), 1)
        self.assertEqual(self.dispatches[0]["ref"], "main")
        self.assertEqual(set(self.dispatches[0]["inputs"]), {"group", "job"})
        self.assertEqual(self.claim_job(), self.ticket)
        self.assertEqual((self.root / "outputs").read_text(), "owner=example\nrepo=ledger\n")
        self.assertEqual(os.stat(self.root / "review-ticket.json").st_mode & 0o777, 0o600)
        with self.assertRaises(RequestError) as err:
            claim(self.env)
        self.assertEqual(err.exception.status, 410)

    def test_only_explicit_pr_commands_and_the_exact_label(self):
        comment, label = event(), event("pull_request")

        def ignored(data, kind="issue_comment"):
            self.assertEqual(self.deliver(data, kind), 204)

        for action in ["edited", "deleted"]:
            ignored(dict(comment, action=action))
        for text in ["/review now", "Please /review", ">/review", "/review\n/review", "/REVIEW"]:
            ignored(dict(comment, comment=dict(comment["comment"], body=text)))
        for action in ["opened", "synchronize", "unlabeled", "reopened", "closed", "edited"]:
            ignored(dict(label, action=action), "pull_request")
        ignored(dict(label, label={"name": "review"}), "pull_request")
        ignored(comment, "push")
        ignored(dict(comment, issue={"state": "open"}))
        ignored(dict(comment, issue=dict(comment["issue"], state="closed")))
        self.assertEqual(self.dispatches, [])
        self.assertEqual(self.deliver(label, "pull_request"), 202)
        ticket = self.claim_job()
        self.assertIsNone(ticket.comment)
        self.assertEqual(ticket.head, HEAD)

    def test_unknown_or_reassigned_identities_do_not_dispatch(self):
        for section, key, value in [
            ("sender", "type", "Bot"),
            ("repository", "id", 55),
            ("repository", "full_name", "someone/ledger"),
            ("installation", "id", 88),
            ("sender", "id", 89),
        ]:
            data = event()
            data[section][key] = value
            self.assertEqual(self.deliver(data), 204)
        denied = event()
        denied["sender"]["id"] = denied["comment"]["user"]["id"] = 89
        self.assertEqual(self.deliver(denied), 204)
        self.access.write_text(
            '{"42": {"repository": "example/ledger", "installation": 33, "requesters": [true]}}'
        )
        self.assertEqual(self.deliver(event()), 204)
        self.access.write_text("{invalid")
        self.assertEqual(self.deliver(event()), 503)
        self.assertEqual(self.calls, [])

    def test_invalid_signature_malformed_event_and_unsafe_outputs_fail_closed(self):
        self.assertEqual(self.deliver(event(), HTTP_X_HUB_SIGNATURE_256="sha256=bad"), 401)
        self.assertEqual(self.deliver(event(), HTTP_X_GITHUB_DELIVERY="bad"), 400)
        self.assertEqual(self.deliver({}), 400)
        self.assertEqual(self.post("/webhook", b"X" * 2_000_001)[0], 413)
        self.assertEqual(self.post("/unknown", b"{}")[0], 404)
        for key, value in [
            ("repo_id", True),
            ("login", "a/../b"),
            ("number", -1),
            ("repository", "x/..\nrepo=y"),
            ("repository", "x/.."),
            ("head", HEAD),
            ("comment", None),
        ]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                Ticket(**{**self.ticket.fields(), key: value})
        for changes in [
            {"WEBHOOK_SECRET": "tiny"},
            {"CONTROL_REPOSITORY": "bad/path/x"},
            {"CLAIM_SECRET": self.config["WEBHOOK_SECRET"]},
        ]:
            with self.assertRaises(ValueError):
                Relay({**self.config, **changes})
        self.assertEqual(self.calls, [])

    def test_repeated_body_or_delivery_only_dispatches_once(self):
        headers = {"HTTP_X_GITHUB_DELIVERY": "a" * 36}
        self.assertEqual(self.deliver(event(), **headers), 202)
        self.assertEqual(self.deliver(event()), 204)
        self.assertEqual(self.deliver(dict(event(), extra=1), **headers), 204)
        self.assertEqual(len(self.dispatches), 1)
        self.assertEqual(self.claim_job(), self.ticket)
        with closing(sqlite3.connect(self.config["REVIEW_INBOX"])) as db:
            self.assertIsNone(db.execute("select ticket from receipts").fetchone()[0])

    def test_retry_after_failed_dispatch_and_independent_bearer(self):
        self.fail_dispatch = True
        self.assertEqual(self.deliver(event()), 502)
        first = self.dispatches[0]["inputs"]["job"]
        self.assertIsNone(self.relay.inbox.take(first))
        self.fail_dispatch = False
        self.assertEqual(self.deliver(event()), 202)
        raw = json.dumps(self.dispatches[-1]["inputs"]).encode()
        self.assertEqual(self.post("/claim", raw, HTTP_AUTHORIZATION="Bearer " + "w" * 40)[0], 401)
        self.assertEqual(self.claim_job(), self.ticket)

    def test_inbox_serializes_competing_runners(self):
        self.deliver(event())
        job = self.dispatches[-1]["inputs"]["job"]
        with ThreadPoolExecutor(max_workers=5) as pool:
            tickets = list(pool.map(self.relay.inbox.take, [job] * 5))
        self.assertEqual(tickets.count(self.ticket), 1)
        self.assertEqual(tickets.count(None), 4)

    def test_expired_or_revoked_ticket_is_denied(self):
        with patch("pilot.relay.time.time", return_value=10):
            self.deliver(event())
        with (
            patch("pilot.relay.time.time", return_value=10 + JOB_TTL),
            self.assertRaises(RequestError),
        ):
            self.claim_job()
        self.deliver(event("pull_request"), "pull_request")
        self.access.write_text("{}")
        with self.assertRaises(RequestError):
            self.claim_job()
        self.assertFalse((self.root / "outputs").exists())

    def test_invalid_dispatch_or_concurrency_group_cannot_claim_target(self):
        self.deliver(event())
        self.dispatches[-1]["inputs"]["group"] = "42-18"
        with self.assertRaises(ReviewError):
            self.claim_job()
        with self.assertRaises(ReviewError):
            claim({**self.env, "PILOT_JOB": "head\nrepo=elsewhere"})
        self.assertFalse((self.root / "outputs").exists())
        self.assertEqual(from_event("issue_comment", event()).group, "42-7")
