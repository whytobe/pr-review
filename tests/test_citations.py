"""End-to-end citation resolution and private failure summaries."""

import json
import os
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from pilot.citations import index_patches
from pilot.context import DIFF_LIMIT, anchors
from pilot.model import Usage
from pilot.transport import ReviewError
from pilot.worker import failure_diagnostic, main, run

from .support import CLEAN, FINDING, PilotCase, completion, event


class CitationTests(PilotCase):
    def data(self, n=0):
        return json.loads(self.prompts[n]["messages"][1]["content"])

    def add_hunks(self):
        self.files.append(
            {
                "filename": "lib/ราคา.py",
                "sha": "7" * 40,
                "status": "modified",
                "additions": 1,
                "deletions": 1,
                "patch": "@@ -3,2 +3 @@ title\n-old\n same\n@@ -10 +9,2 @@\n ok\n+[1]-text"
                "\n\\ No newline at end of file",
            }
        )
        self.pr.update(changed_files=2, additions=2, deletions=2)

    def test_ids_bind_once_across_files_hunks_and_optional_context(self):
        self.add_hunks()
        self.responses.append(completion({"read": ["rules.md"]}))
        self.run_worker(dict(CLEAN, findings=[dict(FINDING, change_id=i) for i in (3, 4, 2, 1)]))
        initial = self.data()
        self.assertEqual(initial["change_count"], 4)
        self.assertEqual(initial["patches"], self.data(1)["patches"])
        patch_text = initial["patches"][1]["patch"]
        self.assertIn("\n[3]-old\n same\n", patch_text)
        self.assertIn("\n ok\n[4]+[1]-text\n\\ No newline", patch_text)
        for location in (
            "src/total.py:2 (old)",
            "src/total.py:2 (new)",
            "lib/ราคา.py:3 (old)",
            "lib/ราคา.py:10 (new)",
        ):
            self.assertIn(location, self.review)
        self.assertNotIn("change_id", self.review)

    def test_compact_numbering_across_full_budget_patches(self):
        self.add_hunks()
        spare = DIFF_LIMIT - sum(len(f["patch"]) for f in self.files)
        self.files[0]["patch"] += "x" * spare
        self.run_worker(dict(CLEAN, findings=[dict(FINDING, change_id=4)]))
        self.assertEqual([p["first_change_id"] for p in self.data()["patches"]], [1, 3])
        self.assertEqual(sum(len(p["patch"]) for p in self.data()["patches"]), DIFF_LIMIT)
        self.assertIn("lib/ราคา.py:10 (new)", self.review)

    def test_bad_id_never_becomes_a_partial_verdict_or_a_retry(self):
        missing = {key: val for key, val in FINDING.items() if key != "change_id"}
        for item, kind in [
            (missing, "missing_id"),
            (dict(missing, change_id=0), "id_out_of_range"),
            (dict(missing, change_id=-1), "id_out_of_range"),
            (dict(missing, change_id=987654321), "id_out_of_range"),
            (dict(missing, change_id=False), "invalid_id_type"),
            (dict(missing, change_id=1.0), "invalid_id_type"),
            (dict(missing, change_id="sensitive-value"), "invalid_id_type"),
            (dict(FINDING, path="private.py"), "supplied_coordinates"),
            (dict(FINDING, line=2), "supplied_coordinates"),
            (dict(FINDING, side="new"), "supplied_coordinates"),
        ]:
            with self.subTest(kind=kind):
                usage = Usage()
                self.responses.append(completion(dict(CLEAN, findings=[FINDING, item])))
                with self.assertRaisesRegex(ReviewError, "changed line"):
                    run(self.ticket, self.env, usage)
                self.assertEqual(usage.calls, 1)
                self.assertIn("INCOMPLETE", self.review)
                self.assertNotIn("Blocker", self.review)
                self.assertNotIn("complete:", self.review)
                self.assertNotIn(kind, self.review)
                self.assertIn(kind, usage.diagnostic)
                for forbidden in (
                    "private.py",
                    "987654321",
                    "sensitive-value",
                    FINDING["scenario"],
                ):
                    self.assertNotIn(forbidden, self.review + usage.summary())

    def test_only_safe_diagnostics_survive_a_failed_second_turn(self):
        self.assertEqual(self.deliver(event()), 202)
        self.claim_job()
        self.responses.extend(
            [
                completion({"read": ["rules.md"]}),
                completion(dict(CLEAN, findings=[FINDING, dict(FINDING, change_id="::untrusted")])),
            ]
        )
        with (
            patch.dict(os.environ, self.env),
            redirect_stdout(StringIO()) as log,
            self.assertRaisesRegex(ReviewError, "changed line"),
        ):
            main()
        line = log.getvalue().splitlines()[-1]
        self.assertEqual(
            json.loads(line.removeprefix("Review diagnostic ")),
            {
                "calls": 2,
                "stage": "model",
                "reviewed_patches": 1,
                "changed_lines": 2,
                "reason": "Finding lacks a valid changed line",
                "finding": 2,
                "citation": "invalid_id_type",
            },
        )
        self.assertNotIn("diagnostic", self.review)
        self.assertNotIn("::untrusted", log.getvalue() + self.review)
        self.assertEqual(len(self.prompts), 2)

    def test_untrusted_exceptions_and_report_text_stay_out_of_diagnostics(self):
        for error in (ReviewError("private-token"), ValueError("private-token")):
            self.assertNotIn("private-token", failure_diagnostic(error, "context", 0, None))
        usage = Usage()
        self.responses.append(completion(dict(CLEAN, scope="<!--private-token-->")))
        with self.assertRaises(ReviewError):
            run(self.ticket, self.env, usage)
        self.assertIn('"stage": "report"', usage.diagnostic)
        self.assertNotIn("private-token", usage.summary() + self.review)

    def test_ambiguous_and_zero_coordinates_are_never_indexed(self):
        for patch_text, count in [
            ("@@ -0,0 +0 @@\n+zero", 1),
            ("@@ -0,0 +1 @@\n+one\n@@ -0,0 +1 @@\n+again", 2),
        ]:
            with self.assertRaisesRegex(ReviewError, "Invalid patch hunk"):
                anchors({"patch": patch_text, "additions": count, "deletions": 0})

    def test_index_cannot_expand_the_verified_line_set(self):
        context = SimpleNamespace(
            patches=[{"path": "example", "patch": "@@ -1 +1 @@\n-before\n+after"}],
            lines={"example": {("old", 1)}},
        )
        with self.assertRaisesRegex(ReviewError, "Invalid patch hunk"):
            index_patches(context)

    def test_malformed_or_overlong_finding_lists_fail_before_resolution(self):
        for value in (None, "private-token", [None], [FINDING] * 6):
            usage = Usage()
            self.responses.append(completion(dict(CLEAN, findings=value)))
            with self.assertRaisesRegex(ReviewError, "Invalid review fields"):
                run(self.ticket, self.env, usage)
            self.assertEqual(usage.calls, 1)
            self.assertIn("INCOMPLETE", self.review)
            self.assertNotIn("private-token", usage.summary() + self.review)
            self.assertNotIn("🟢", self.review)
