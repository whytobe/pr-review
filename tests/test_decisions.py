"""Behavior of the single App comment, including rechecks and missing evidence."""

import json

from pilot.report import MARKER, previous_findings, report
from pilot.transport import ReviewError
from pilot.worker import run

from .support import CLEAN, FINDING, FIXED, QUESTION, PilotCase


class Decisions(PilotCase):
    def revise(self):
        self.pr["head"]["sha"] = f"{len(self.prompts):040x}"

    def test_first_line_and_counts_belong_to_the_worker(self):
        self.run_worker()
        body = self.review
        self.assertTrue(body.splitlines()[2].startswith("## 🟢 PASS"))
        self.assertIn(self.pr["head"]["sha"][:8], body.splitlines()[2])
        self.assertIn("0 blockers · 0 warnings · 0 questions", body)
        self.assertIn("Risk** · High (money)", body)
        self.assertIn("Blast radius** · Medium", body)
        self.assertIn(CLEAN["scope"], body)
        self.assertIn("| Correctness | 🟢 Pass | Refund sign and amount. |", body)
        self.assertNotIn("Security", body)
        self.assertIn("CI and approvals", body)
        self.assertIn("Already reviewed", run(self.ticket, self.env))
        self.assertEqual((len(self.writes), len(self.prompts)), (1, 1))

    def test_risk_follows_the_changed_behavior_even_when_the_review_passes(self):
        for basis, risk in [
            ("money", "High"),
            ("access", "High"),
            ("data_loss", "High"),
            ("critical_flow", "High"),
            ("recoverable", "Medium"),
            ("minor", "Low"),
        ]:
            with self.subTest(basis=basis):
                body = report(dict(CLEAN, risk_basis=basis, blast_radius="low"), None)
                self.assertIn("🟢 PASS", body)
                self.assertIn(f"**Risk** · {risk}", body)
                self.assertIn("**Blast radius** · Low", body)

    def test_oversized_escaped_output_cannot_replace_a_report_with_a_partial_verdict(self):
        long_text = "ok" + '"' * 498
        large = dict.fromkeys(("scenario", "evidence", "impact", "test", "fix"), long_text)
        with self.assertRaisesRegex(ReviewError, "too large"):
            self.run_worker(dict(CLEAN, findings=[{**FINDING, **large}] * 5))
        self.assertIn("⚪ INCOMPLETE", self.review.splitlines()[1])
        self.assertIn(self.pr["head"]["sha"][:8], self.review.splitlines()[1])
        self.assertNotIn("complete:", self.review)
        self.assertEqual(len(self.writes), 1)

    def test_recheck_numbers_survive_reordering_and_only_open_items_carry_forward(self):
        warning = dict(FINDING, severity="important", scenario="No warning for a late refund.")
        self.run_worker(dict(CLEAN, findings=[warning, FINDING]))
        self.revise()
        remaining = dict(FIXED, id=2, status="open", finding=1, evidence="Warning still absent.")
        with self.assertRaises(ReviewError):
            self.run_worker(dict(CLEAN, follow_up=[FIXED, FIXED]))
        self.run_worker(dict(CLEAN, findings=[warning], follow_up=[remaining, FIXED]))
        body = self.review
        self.assertIn("🟡 CAUTION", body)
        self.assertIn("**Resolved** · Blocker", body)
        self.assertIn("**Still open at src/total.py:2** · Important", body)
        self.assertLess(body.index("**Resolved**"), body.index("**Still open"))
        self.assertEqual(len(previous_findings(body)), 1)
        self.assertIn(warning["scenario"], previous_findings(body)[0])

    def test_warning_question_and_blocker_precedence(self):
        warning = dict(
            FINDING, severity="important", area="testing", impact="A bad sign passes CI."
        )
        duplicate_area = dict(QUESTION, area="correctness")
        self.run_worker(
            dict(
                CLEAN,
                risk_basis="minor",
                blast_radius="low",
                findings=[warning, FINDING],
                questions=[QUESTION, duplicate_area],
            )
        )
        body = self.review
        self.assertTrue(body.splitlines()[2].startswith("## 🔴 BLOCK"))
        self.assertIn("1 blocker · 1 warning · 2 questions", body)
        self.assertIn("| Correctness | 🔴 Fail |", body)
        self.assertEqual(body.count("| Correctness |"), 1)
        self.assertIn("| Tests | 🟡 Warning |", body)
        self.assertIn("| Release & operations | ⚪ Unverified |", body)
        self.assertLess(body.index(FINDING["impact"]), body.index("<details>"))
        self.assertEqual(body.count(FINDING["impact"]), 1)
        self.assertEqual(body.count(warning["impact"]), 1)
        self.assertIn("**Blocker**", body)
        self.assertLess(body.index("**Blocker**"), body.index("**Important**"))
        self.assertNotIn("🟢 PASS", body)

    def test_question_alone_and_important_alone_require_attention(self):
        self.run_worker(dict(CLEAN, checked=[], questions=[QUESTION]))
        self.assertTrue(self.review.splitlines()[2].startswith("## 🟡 CAUTION"))
        self.assertIn("0 blockers · 0 warnings · 1 question", self.review)
        self.assertIn(QUESTION["question"], self.review)
        self.assertEqual(self.review.split("<details>")[0].count(QUESTION["question"]), 1)
        self.revise()
        self.run_worker(dict(CLEAN, checked=[], findings=[dict(FINDING, severity="important")]))
        self.assertIn("## 🟡 CAUTION", self.review)
        self.assertIn("0 blockers · 1 warning · 0 questions", self.review)
        self.assertEqual(self.review.count(FINDING["impact"]), 1)

    def test_only_the_leading_question_moves_into_the_summary(self):
        extra = {"area": "compatibility", "question": "Can the old client read this?"}
        self.run_worker(dict(CLEAN, questions=[QUESTION, extra]))
        visible = self.review.split("<details>")[0]
        self.assertIn("Verify · Release & operations", visible)
        self.assertEqual(visible.count(QUESTION["question"]), 1)
        self.assertEqual(visible.count(extra["question"]), 1)
        self.assertIn("2 questions", visible)

    def test_an_observation_cannot_clear_overall_requirements_when_access_is_broken(self):
        self.run_worker(
            dict(
                CLEAN,
                checked=[{"area": "requirements", "evidence": "Archived records are filtered."}],
                findings=[dict(FINDING, area="security")],
            )
        )
        self.assertIn("| Requirements | Checked only |", self.review)
        self.assertNotIn("🟢", self.review)
        self.assertLess(
            self.review.index("| Security & privacy |"), self.review.index("| Requirements |")
        )

    def test_no_forged_verdict_or_implicit_pass(self):
        row = CLEAN["checked"][0]
        for bad in [
            {"verdict": "PASS"},
            {"checked": []},
            {"scope": ""},
            {"risk": "safe"},
            {"risk_basis": "low"},
            {"risk_basis": "high"},
            {"blast_radius": None},
            {"checked": [row, row]},
            {"checked": [dict(row, area="lint")]},
            {"checked": [dict(row, evidence=" ")]},
            {"checked": [dict(row, status="pass")]},
            {"questions": [dict(QUESTION, area="other")]},
            {"scope": "All good\n## 🟢 PASS"},
            {"scope": "x" * 501},
            {"follow_up": [FIXED]},
            {"follow_up": "Resolved"},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                self.run_worker({**CLEAN, **bad})
            self.assertTrue(self.review.splitlines()[1].startswith("## ⚪ INCOMPLETE"))
            for forbidden in ("0 blockers", "🟢 PASS", "<!-- complete:", "Risk**"):
                self.assertNotIn(forbidden, self.review)

    def test_table_cells_are_escaped_and_untrusted(self):
        unsafe = "Note | @admin <details> [x](url) ![p](img) *ok*"
        result = dict(CLEAN, checked=[{"area": "security", "evidence": unsafe}], scope=unsafe)
        rendered = report(result, None)
        self.assertNotIn("@admin", rendered)
        self.assertNotIn("[x]", rendered)
        self.assertEqual(rendered.count("<details>"), 1)
        self.assertIn("&lt;details&gt;", rendered)
        self.assertIn(r"Note \|", rendered)

    def test_new_review_tracks_every_prior_item_even_after_an_incomplete_run(self):
        self.run_worker(dict(CLEAN, findings=[FINDING]))
        self.revise()
        with self.assertRaises(ReviewError):
            self.run_worker(CLEAN)
        self.assertIn("⚪ INCOMPLETE", self.review)
        self.assertNotIn("🟢 PASS", self.review)
        self.run_worker(
            dict(
                CLEAN,
                follow_up=[dict(FIXED, status="unverified", evidence="The helper is missing.")],
            )
        )
        self.assertIn("🟡 CAUTION", self.review)
        self.assertIn("Unverified", self.review)
        self.assertIn("The helper is missing.", self.review)
        self.revise()
        self.run_worker(dict(CLEAN, follow_up=[FIXED]))
        self.assertIn("🟢 PASS", self.review)
        self.assertIn("Resolved", self.review)
        self.assertIn("src/total.py:2", self.review)
        self.assertIn(FIXED["evidence"], self.review)
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Already reviewed", run(self.ticket, self.env))
        self.assertEqual(len(self.prompts), 4)

    def test_open_rechecks_link_to_a_valid_current_finding(self):
        self.run_worker(dict(CLEAN, findings=[FINDING]))
        self.revise()
        remaining = dict(FIXED, status="open", finding=1, evidence="The sign is still wrong.")
        for notes in [
            [remaining],
            [FIXED, FIXED],
            [dict(FIXED, id=2)],
            [dict(FIXED, id=True)],
            [dict(FIXED, finding=1)],
        ]:
            with self.subTest(notes=notes), self.assertRaises(ReviewError):
                self.run_worker(dict(CLEAN, follow_up=notes))
        self.run_worker(dict(CLEAN, findings=[FINDING], follow_up=[remaining]))
        self.assertIn("## 🔴 BLOCK", self.review)
        self.assertIn("Still open", self.review)
        self.assertIn(remaining["evidence"], self.review)

    def test_legacy_comment_and_large_reports_keep_each_anchor_within_budget(self):
        old = (
            MARKER
            + "\n## AI review · advisory\n\n"
            + "\n\n".join(
                f"**Blocker** · old_{i}.py:2 (new) · introduced\n- Scenario · "
                + "A" * 400
                + "\n- Evidence · "
                + "B" * 490
                + "\n- Impact · "
                + "C" * 400
                for i in range(1, 6)
            )
        )
        self.comments.append(
            {"id": 81, "user": {"type": "Bot", "login": "pilot[bot]"}, "body": old}
        )
        self.run_worker(dict(CLEAN, follow_up=[dict(FIXED, id=i) for i in range(1, 6)]))
        previous = json.loads(self.prompts[-1]["messages"][1]["content"])["previous_report"]
        self.assertLessEqual(len(previous), 5000)
        for i in range(1, 6):
            self.assertIn(f"old_{i}.py:2", previous)
            self.assertIn(rf"old\_{i}.py:2", self.review)
        self.assertEqual(self.writes[0][:2], ("PATCH", "/issues/comments/81"))
