"""Evidence boundaries for mixed diffs and bounded context rounds."""

import hashlib
import json
from unittest.mock import patch

from pilot.context import DIFF_LIMIT, HEAD_TEXT_LIMIT, MAX_CONTEXT, Context, excerpt
from pilot.model import line_ranges
from pilot.transport import GitHub, RequestError, ReviewError
from pilot.worker import run

from .support import (
    CLEAN,
    CONFIG_BLOB,
    FINDING,
    FIXED,
    SOURCE,
    PilotCase,
    blob,
    completion,
)


class EvidenceTests(PilotCase):
    def add_file(self, path, text=None, *, oid="1", status="modified"):
        item = {
            "filename": path,
            "sha": oid * 40,
            "status": status,
            "additions": int(text is not None),
            "deletions": 0,
        }
        if text is not None:
            item["patch"] = "@@ -0,0 +1 @@\n+" + text
        self.files.append(item)
        self.pr["changed_files"] += 1
        self.pr["additions"] += item["additions"]
        return item

    def data(self, index=0):
        return json.loads(self.prompts[index]["messages"][1]["content"])

    def test_anchor_hints_cover_changed_lines_only_and_never_displace_a_patch(self):
        self.assertEqual(line_ranges([11, 4, 7, 3, 9, 10]), "3-4,7,9-11")
        self.files[0]["patch"] = "@@ -962,2 +962,2 @@\n same\n-old\n+new"
        self.run_worker()
        self.assertEqual(self.data()["patches"][0]["cite"], {"old": "963", "new": "963"})
        self.pr["title"] += " large"
        original = self.files[0]["patch"]
        self.files[0]["patch"] = original + "x" * (DIFF_LIMIT - len(original))
        self.run_worker()
        self.assertNotIn("cite", self.data(1)["patches"][0])
        self.assertEqual(len(self.data(1)["patches"][0]["patch"]), DIFF_LIMIT)

    def test_mixed_missing_patch_lists_every_gap_and_never_passes(self):
        self.add_file("manual.png")
        self.add_file("private/guide.html", oid="2")
        self.files[-1]["additions"] = 10
        self.pr["additions"] += 10
        self.github["/git/blobs/" + CONFIG_BLOB] = blob("@context manual.png")
        self.run_worker()
        self.assertIn("🟡 CAUTION", self.review)
        self.assertIn("1 of 3", self.review)
        self.assertNotIn("🟢", self.review)
        self.assertIn("manual.png", self.review)
        self.assertIn("private/guide.html", self.review)
        self.assertIn("No text patch", self.review)
        self.assertEqual(self.data()["available_files"], ["src/total.py"])
        self.assertEqual(len(self.data()["patches"]), 1)
        self.assertEqual(self.data()["omitted_file_count"], 2)
        self.assertFalse(any("/git/blobs/" + "1" * 40 in url for _, url in self.calls))
        self.assertIn("Already reviewed", run(self.ticket, self.env))

    def test_blocker_survives_partial_coverage_but_omitted_lines_are_invalid(self):
        self.add_file("docs/plot.zip")
        self.run_worker(dict(CLEAN, findings=[FINDING]))
        self.assertIn("🔴 BLOCK", self.review)
        self.assertIn("docs/plot.zip", self.review)
        self.pr["title"] += " revised"
        with self.assertRaises(ReviewError):
            self.run_worker(
                dict(CLEAN, findings=[dict(FINDING, path="docs/plot.zip")], follow_up=[FIXED])
            )
        self.assertIn("changed line", self.review)
        self.assertIn("Unverified", self.review)
        self.assertNotIn("<!-- complete:", self.review)

    def test_no_usable_patch_never_calls_the_provider_or_leaks_markdown(self):
        self.files[0].update(filename="a/@a[read](me)!.png", patch=None)
        with self.assertRaises(ReviewError):
            run(self.ticket, self.env)
        self.assertFalse(self.prompts)
        self.assertIn("No complete text patches", self.review)
        self.assertNotIn("@a", self.review)
        self.assertNotIn("[read]", self.review)
        self.assertIn(".png", self.review)
        self.assertNotIn("No findings", self.review)

    def test_skip_whole_documents_and_keep_validated_small_patches_in_source_order(self):
        large = self.add_file("lib/table.py", "z" * (DIFF_LIMIT - 30))
        self.add_file("small.py", "small", oid="2")
        self.run_worker()
        self.assertEqual([p["path"] for p in self.data()["patches"]], ["src/total.py", "small.py"])
        self.assertNotIn("lib/table.py", self.data()["available_files"])
        self.assertNotIn(large["patch"], str(self.prompts))
        self.assertIn("96,000", self.review)
        self.assertIn("lib/table.py", self.review)
        self.assertIn("2 of 3", self.review)
        self.assertNotIn("🟢", self.review)

    def test_security_and_consistency_checks_apply_even_to_omitted_files(self):
        extra = self.add_file("diagram.png")
        for changes in (
            {"previous_filename": "keys/private.pem"},
            {"filename": ".env"},
            {"filename": "src/total.py"},
            {"patch": "@@ -0,0 +1 @@\n+" + "x" * DIFF_LIMIT},
        ):
            with self.subTest(keys=list(changes)), patch.dict(extra, changes):
                with self.assertRaises(ReviewError):
                    run(self.ticket, self.env)
                self.assertIn("INCOMPLETE", self.review)
                self.assertNotIn("keys/private.pem", self.review)
        self.assertEqual(self.prompts, [])

    def test_recheck_cannot_clear_unseen_file(self):
        self.run_worker(dict(CLEAN, findings=[FINDING]))
        self.pr["title"] += " revision"
        self.files[0]["patch"] = None
        self.add_file("another.py", "hello")
        self.run_worker(dict(CLEAN, follow_up=[FIXED]))
        self.assertIn("Unverified", self.review)
        self.assertNotIn("Resolved", self.review)

    def test_budget_is_shared_and_hunks_near_the_end_get_complete_utf8_lines(self):
        self.files[0]["patch"] = "@@ -800 +800 @@\n-before\n+changed"
        self.add_file("small.py", "new", oid="2")
        self.github["/git/blobs/" + SOURCE] = blob(
            ("ชั่วโมง\n" * 798) + "nearby\nchanged\n" + "line\n" * 10000 + "far-end\n"
        )
        self.github["/git/blobs/" + "2" * 40] = blob("new\n")
        self.responses.append(completion({"read": ["src/total.py", "rules.md", "small.py"]}))
        self.run_worker()
        self.assertEqual(self.data()["context_budget"]["bytes"], MAX_CONTEXT)
        self.assertEqual(self.data()["context_budget"]["files"], 3)
        self.assertEqual(self.data(1)["context_budget"]["bytes"], 0)
        files = self.data(1)["files"]
        self.assertLessEqual(sum(len(f["text"].encode()) for f in files.values()), MAX_CONTEXT)
        self.assertTrue(files["src/total.py"]["excerpt"])
        self.assertIn("nearby\nchanged", files["src/total.py"]["text"])
        self.assertNotIn("far-end", files["src/total.py"]["text"])
        self.assertIn("rules.md", files)
        self.assertEqual(files["small.py"]["text"], "new\n")
        self.assertIn("excerpt", self.review.lower())

    def test_forbidden_read_is_rejected_before_fetching_even_the_first_blob(self):
        for paths in [["src/total.py"] * 2, ["src/total.py", "extra.py"]]:
            with self.assertRaises(ReviewError):
                self.run_worker({"read": paths})
            self.assertNotIn("/git/blobs/" + SOURCE, str(self.calls))
            self.assertIn("context", self.review.lower())

    def test_removed_or_missing_declared_path_cannot_be_read_via_the_base(self):
        self.add_file("rules.md", status="removed")
        ctx = Context(GitHub("target-only", "example/ledger"), self.pr)
        with self.assertRaises(ReviewError):
            ctx.read(["rules.md"])

    def test_added_files_are_not_advertised_twice(self):
        self.add_file("all.py", "complete", status="added")
        self.run_worker()
        self.assertIn("all.py", str(self.data()["patches"]))
        self.assertNotIn("all.py", self.data()["available_files"])

    def test_whole_file_match_prevents_redundant_reads_but_keeps_unseen_suffix_available(self):
        for suffix in ("\n", "", "\nmore\n"):
            with self.subTest(suffix=suffix):
                self.pr["title"] += " edit"
                data = ("ราคา" + suffix).encode()
                sha = hashlib.sha1(
                    f"blob {len(data)}\0".encode() + data, usedforsecurity=False
                ).hexdigest()
                change = "@@ -1 +1 @@\n-old\n+ราคา"
                if not suffix:
                    change += "\n\\ No newline at end of file"
                self.files[0].update(sha=sha, patch=change)
                self.run_worker()
                self.assertEqual(
                    "src/total.py" in self.data(-1)["available_files"], "more" in suffix
                )

    def test_three_large_requests_use_nearby_complete_lines_not_prefixes(self):
        paths = ["src/total.py", "tax.py", "invoice.py"]
        for n, path in enumerate(paths):
            if n:
                self.add_file(path, "adjusted", oid=str(n))
            file = self.files[n]
            file["patch"] = file["patch"].replace("+1", "+300")
            text = "skip early detail\n" * 298 + f"rule {n}\nadjusted\n" + "กำหนดจำนวน\n" * 1200
            self.github["/git/blobs/" + file["sha"]] = blob(text)
        self.responses.append(completion({"read": paths}))
        self.run_worker()
        data = self.data(1)["files"]
        self.assertEqual(list(data), paths)
        for n, item in enumerate(data.values()):
            self.assertIn(f"rule {n}\nadjusted", item["text"])
            self.assertTrue(item["excerpt"])
            self.assertLessEqual(len(item["text"].encode()), HEAD_TEXT_LIMIT)

    def test_sparse_windows_merge_overlaps_cover_deletions_and_preserve_newlines(self):
        text = "\r\n".join(f"row {n}" for n in range(1, 201))
        patch = "@@ -1 +1 @@\n@@ -25 +25 @@\n@@ -197 +196,0 @@"
        sample = excerpt(text, patch, 1_500)
        self.assertEqual(sample.count("@@ lines"), 2)
        self.assertEqual(sample.count("row 25\r\n"), 1)
        self.assertIn("row 197", sample)
        self.assertNotIn("row 120", sample)
        self.assertLessEqual(len(sample.encode()), 1_500)
        with self.assertRaises(ReviewError):
            excerpt("ก" * 100, "@@ -1 +1 @@", 200)

    def test_sensitive_binary_only_never_names_the_path_or_uses_the_model(self):
        self.files[0].update(filename="internal/.env.stage", patch=None)
        with self.assertRaises(ReviewError):
            self.run_worker()
        self.assertIn("Path requires manual review", self.review)
        self.assertNotIn(".env.stage", self.review)
        self.assertEqual(len(self.prompts), 0)

    def test_causes_are_specific_and_do_not_echo_arbitrary_provider_errors(self):
        for error, why in [
            (RequestError(429), "429"),
            (ReviewError("unexpected private-token"), "controller"),
        ]:
            with self.subTest(why=why), patch("pilot.model.send", side_effect=error):
                with self.assertRaises(ReviewError):
                    run(self.ticket, self.env)
                self.assertNotIn("private-token", self.review)
                self.assertIn(why, self.review)
                self.assertIn("INCOMPLETE", self.review)

    def test_token_cap_is_not_a_pass_or_a_paid_retry(self):
        self.responses.append(completion(CLEAN, reason="length"))
        with self.assertRaises(ReviewError):
            run(self.ticket, self.env)
        self.assertIn("output token limit", self.review)
        self.assertNotIn("<!-- complete:", self.review)
        self.assertEqual(len(self.prompts), 1)
