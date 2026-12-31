import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from pilot.context import anchors, decode, safe_path
from pilot.model import Usage
from pilot.report import report
from pilot.transport import NoRedirect, ReviewError, endpoint, send
from pilot.worker import publish, run

from .support import CLEAN, QUESTION, PilotCase, blob, completion
from .support import FINDING as WIRE_FINDING

# The report receives a controller-resolved location, never the wire ID.
FINDING = {key: value for key, value in WIRE_FINDING.items() if key != "change_id"}
FINDING.update(path="src/total.py", side="new", line=2)


class BoundsTests(PilotCase):
    def test_multiple_hunks_deleted_lines_and_localized_paths(self):
        path = safe_path("schema/001_ราคา.sql")
        changed = anchors(
            {
                "patch": "@@ -3,2 +3 @@ title\n-old\n same\n@@ -10 +9,2 @@\n ok\n+added\n\\ No newline at end of file\n",
                "additions": 1,
                "deletions": 1,
            }
        )
        self.assertEqual(changed, {("old", 3), ("new", 10)})
        context = SimpleNamespace(lines={path: changed})
        rendered = report(
            dict(
                CLEAN,
                findings=[
                    dict(FINDING, path=path, line=3, side="old", severity="important"),
                    dict(FINDING, path=path, line=10),
                ],
            ),
            context,
        )
        self.assertLess(rendered.index("Blocker"), rendered.index("Important"))
        self.assertIn("ราคา.sql:3 (old)", rendered)
        for override in [
            {"side": "old"},
            {"line": 3},
            {"path": "x"},
            {"origin": "old"},
            {"line": True},
            {"evidence": None},
            {"test": ""},
        ]:
            entry = {**FINDING, "path": path, "line": 10, **override}
            with self.assertRaises(ReviewError):
                report(dict(CLEAN, findings=[entry]), context)

    def test_unsafe_or_incomplete_model_fields_are_rejected(self):
        for invalid in [
            {"checked": [dict(CLEAN["checked"][0], evidence=".")]},
            {"checked": [dict(CLEAN["checked"][0], evidence="x")]},
            {"questions": [1]},
            {"questions": [QUESTION] * 4},
            {"findings": [FINDING] * 6},
            {"findings": [{}]},
            {"checked": "x\nhidden"},
            {"checked": "x" * 501},
            {"checked": "<think>secret"},
            {"checked": "![x](https://invalid.example)"},
            {"checked": "<!-- other -->"},
            {"follow_up": None},
            {"extra": "bypass"},
        ]:
            with self.subTest(invalid=list(invalid)), self.assertRaises(ReviewError):
                report({**CLEAN, **invalid}, None)
        text = report(
            dict(CLEAN, questions=[dict(QUESTION, question="@owner [x](link) <img>")]), None
        )
        self.assertIn("Open questions", text)
        for raw in ("No findings", "@owner", "[x]", "<img>"):
            self.assertNotIn(raw, text)
        with self.assertRaises(ReviewError):
            self.run_worker('{"findings":[{}],' + json.dumps(CLEAN)[1:])
        self.assertIn("Review incomplete", self.review)

    def test_patch_syntax_and_binary_data(self):
        for patch_text in ["unknown", "@@ -1 +1 @@\n a\n b", "@@ -1 +1 @@\n@@ -3 +3 @@\n b"]:
            with self.assertRaises(ReviewError):
                anchors({"patch": patch_text, "additions": 0, "deletions": 0})
        for invalid in [
            blob("\x00"),
            dict(blob("ok"), size=3),
            dict(blob("ok"), content="!"),
            dict(blob("ok"), content="/w==", size=1),
        ]:
            with self.assertRaises(ReviewError):
                decode(invalid, 10)
        for name in [
            "test/.env.local",
            "credentials.json",
            "folder/../file",
            "/etc/config",
            "path\\test",
            ".npmrc",
            "x/.ssh/config",
            "a\nb",
            "key.p12",
        ]:
            with self.assertRaises(ReviewError):
                safe_path(name)

    def test_private_endpoints_and_transport_limits(self):
        for bad in [
            "http://host",
            "https://user@host",
            "https://host/?secret",
            "file:///tmp/a",
            "https://host/#fragment",
            "//host",
        ]:
            with self.assertRaises(ReviewError):
                endpoint(bad)
        self.assertEqual(endpoint("https://model.example/v1/"), "https://model.example/v1")
        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, "", {}, "https://other"))
        for raw in [b"upstream-private-error", b"{" * 25]:
            response = io.BytesIO(raw)
            response.status = 200
            with patch("pilot.transport.request.build_opener") as opener:
                opener.return_value.open.return_value = response
                with self.assertRaises(ReviewError) as error:
                    send("GET", "https://model.example", {}, limit=22)
                self.assertNotIn("private", str(error.exception))

    def test_upstream_publish_must_confirm_the_written_body_and_id(self):
        github = MagicMock()
        for result in [{"body": "other", "id": 7}, {"body": "same", "id": 8}]:
            github.write.return_value = result
            with self.assertRaises(ReviewError):
                publish(github, 7, {"id": 7}, "same")

    def test_count_model_attempts_and_report_partial_usage_without_guessing(self):
        usage = Usage()
        self.responses.extend(
            [
                dict(
                    completion({"read": ["rules.md"]}),
                    usage={"prompt_tokens": 18, "completion_tokens": 12},
                ),
                429,
            ]
        )
        with self.assertRaises(ReviewError):
            run(self.ticket, self.env, usage)
        self.assertEqual((usage.calls, usage.reported, usage.inputs, usage.outputs), (2, 1, 18, 12))
        self.assertIn("18 input and 12 output", usage.summary())
        usage.record(completion(CLEAN, fmt="anthropic"), "anthropic")
        self.assertEqual((usage.inputs, usage.outputs), (59, 30))
        usage.record({"usage": {"input_tokens": "secret", "output_tokens": 5}}, "anthropic")
        self.assertNotIn("secret", usage.summary())
