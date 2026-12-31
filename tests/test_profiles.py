"""Exercise the deployed profile, including denial, incomplete output and cache boundaries."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from pilot.assessment import AREAS, selection_paths
from pilot.model import Usage, review_instructions, selection_input
from pilot.providers import GO, OPENAI, Provider
from pilot.transport import RequestError, ReviewError
from pilot.worker import run

from .support import CLEAN, FINDING, FIXED, QUESTION, PilotCase, completion

FLASH = "go/deepseek-v4.1-flash"
SOL = "openai/gpt-6.2-sol/high"
NO_CHECKS = dict.fromkeys(AREAS)
FLASH_CLEAN = dict(CLEAN, checked=dict(NO_CHECKS, correctness="Refund sign and amount."))


def metered(answer, tokens=10, *, inputs=100, reason=None):
    return dict(
        completion(answer, reason=reason),
        usage={"prompt_tokens": inputs, "completion_tokens": tokens},
    )


def payload(call):
    return json.loads(call.args[3]["messages"][1]["content"].split("\n", 1)[1])


def response(answer):
    return {
        "id": "resp_fixture",
        "created_at": 1,
        "object": "response",
        "status": "completed",
        "model": "gpt-6.2-sol",
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "tools": [],
        "output": [
            {"id": "rs_fixture", "type": "reasoning", "summary": []},
            {
                "id": "msg_fixture",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "annotations": [], "text": json.dumps(answer)}],
            },
        ],
        "usage": {
            "input_tokens": 126,
            "output_tokens": 38,
            "total_tokens": 164,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 9},
        },
    }


class Profiles(PilotCase):
    def setUp(self):
        super().setUp()
        self.guard = self.enterContext(patch("pilot.model.confirm_go"))

    def review_profile(self, name, usage=None, **overrides):
        # A stale custom endpoint must never intercept a profile's credential.
        env = {
            **self.env,
            "REVIEW_PROFILE": name,
            "REVIEW_BASE_URL": "https://unrelated.invalid",
            **overrides,
        }
        return run(self.ticket, env, usage)

    def test_go_session_per_review_and_profile_cache(self):
        usage = Usage()
        read = metered({"read": [1]}, 14, inputs=140)
        final = metered(dict(FLASH_CLEAN, findings=[FINDING]), 150, inputs=320)
        with patch(
            "pilot.model.send",
            side_effect=[read, final, completion(dict(CLEAN, follow_up=[FIXED]))],
        ) as send:
            self.review_profile(FLASH, usage)
            self.assertIn("🔴 BLOCK · Fix before merge", self.review)
            self.assertIn("Already reviewed", self.review_profile(FLASH))
            self.review_profile("go/muse-ember-1.1")
            self.assertIn("No findings", self.review)
        self.assertEqual(
            (usage.calls, usage.reported, usage.inputs, usage.outputs), (2, 2, 460, 164)
        )
        sessions = []
        for call, model, limit in zip(
            send.call_args_list,
            ["deepseek-v4.1-flash", "deepseek-v4.1-flash", "muse-ember-1.1"],
            [256, 8178, 4096],
            strict=True,
        ):
            method, url, headers, body = call.args
            self.assertEqual((method, url), ("POST", GO + "/chat/completions"))
            self.assertEqual(headers["Authorization"], "Bearer model-only")
            self.assertIn("whytobe-pr-review", headers["User-Agent"])
            sessions.append(UUID(headers["x-opencode-session"]))
            self.assertEqual(body["model"], model)
            self.assertEqual(
                "follow_up" in body["messages"][1]["content"].splitlines()[0], limit != 256
            )
            self.assertEqual(body["max_tokens"], limit)
            data = payload(call)
            self.assertEqual(data["output_tokens_remaining"], limit)
            self.assertEqual(data["context_budget"]["files"], 0 if limit == 8178 else 2)
            if model == "deepseek-v4.1-flash":
                self.assertNotIn("reasoning_effort", body)
                self.assertEqual(body["thinking"], {"type": "disabled"})
                self.assertEqual(body["response_format"]["type"], "json_schema")
                contract = body["response_format"]["json_schema"]
                self.assertIs(contract["strict"], True)
                schema = contract["schema"]
                if len(sessions) == 1:
                    self.assertEqual(schema["required"], ["read"])
                    self.assertEqual(contract["name"], "selection")
                    self.assertNotIn("follow_up", body["messages"][0]["content"])
                    self.assertNotIn("patches", data)
                    self.assertNotIn("previous_report", data)
                    self.assertNotIn("repository_guidance", data)
                    self.assertEqual(
                        data["candidates"],
                        [
                            {"id": 1, "path": "rules.md", "revision": "base"},
                            {"id": 2, "path": "src/total.py", "revision": "head"},
                        ],
                    )
                else:
                    self.assertEqual(contract["name"], "review")
                    self.assertEqual(data["available_files"], [])
                    self.assertEqual(data["files"]["rules.md"]["text"], "Refunds reduce the total.")
                    self.assertIn("[2]+    return price + refund", data["patches"][0]["patch"])
                    self.assertIn("Check refund signs.", data["repository_guidance"])
                    self.assertNotIn("anyOf", schema)
                    self.assertEqual(set(schema["required"]), set(CLEAN))
            else:
                self.assertNotIn("reasoning_effort", body)
                self.assertNotIn("response_format", body)
            self.assertNotIn("chat_template_kwargs", body)
            self.assertNotIn("model-only", json.dumps(body))
        self.assertEqual(sessions[0], sessions[1])
        self.assertNotEqual(sessions[0], sessions[2])
        self.assertEqual([UUID(c.args[2]) for c in self.guard.call_args_list], sessions)

    def test_flash_never_spends_an_unknown_or_exhausted_remainder(self):
        for count in (None, False, "42", 0, -1, 257, 8192, 9000):
            read = completion({"read": [1]})
            if count is not None:
                read["usage"] = {"prompt_tokens": 100, "completion_tokens": count}
            with (
                self.subTest(count=count),
                patch("pilot.model.send", return_value=read) as send,
                patch("pilot.context.Context.read") as fetch,
            ):
                with self.assertRaisesRegex(ReviewError, "output budget"):
                    self.review_profile(FLASH)
                fetch.assert_not_called()
                send.assert_called_once()
                self.assertIn("Review incomplete", self.review)

    def test_empty_selection_reserves_the_verdict_without_reading(self):
        usage = Usage()
        with (
            patch(
                "pilot.model.send",
                side_effect=[metered({"read": []}, 256), metered(FLASH_CLEAN, 7936)],
            ) as send,
            patch("pilot.context.Context.read") as fetch,
        ):
            self.review_profile(FLASH, usage)
        fetch.assert_not_called()
        self.assertEqual(usage.outputs, 8192)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.guard.call_count, 2)
        result = payload(send.call_args)
        self.assertEqual(send.call_args.args[3]["max_tokens"], 7936)
        self.assertNotIn("files", result)
        self.assertEqual(result["context_budget"]["files"], 0)
        self.assertIn("🟢 PASS", self.review)

    def test_no_candidates_goes_directly_to_a_single_verdict(self):
        self.pr.update(additions=1, deletions=0)
        self.files[0].update(status="added", deletions=0, patch="@@ -0,0 +1 @@\n+enabled = True")
        with (
            patch("pilot.context.instructions", return_value=("", [])),
            patch("pilot.model.send", return_value=metered(FLASH_CLEAN)) as send,
            patch("pilot.context.Context.read") as fetch,
        ):
            self.review_profile(FLASH)
        send.assert_called_once()
        fetch.assert_not_called()
        body = send.call_args.args[3]
        self.assertEqual(body["max_tokens"], 8192)
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(body["response_format"]["json_schema"]["name"], "review")
        self.assertEqual(payload(send.call_args)["available_files"], [])
        self.assertIn("🟢 PASS", self.review)

    def test_selection_sample_is_bounded_separately_from_the_verdict(self):
        paths = [f"src/{i}.py" for i in range(100)]
        raw = "-start\n+" + "a" * 900 + "\n+end"
        context = SimpleNamespace(blobs=paths, patches=[{"path": p, "patch": raw} for p in paths])
        data = selection_input(context, dict(self.pr, body="x" * 9000), paths)
        self.assertEqual(len(data["description_excerpt"]), 1200)
        self.assertEqual(len(data["changes"]), 100)
        self.assertLessEqual(sum(len(c["sample"]) for c in data["changes"]), 8000)
        for change in data["changes"]:
            self.assertTrue(change["truncated"])
            self.assertTrue(change["sample"].startswith("-start"))
            self.assertTrue(change["sample"].endswith("+end"))
        self.assertTrue(all(p["patch"] == raw for p in context.patches))
        self.assertEqual(
            selection_paths({"read": [100, 1, 80]}, paths), [paths[99], paths[0], paths[79]]
        )
        for ids in ([1, 2, 3, 4], [100, 100], [101], [-1], ["1"], [None]):
            with self.subTest(ids=ids), self.assertRaisesRegex(ReviewError, "Invalid context"):
                selection_paths({"read": ids}, paths)

    def test_flash_reports_verdict_failures_without_a_third_attempt(self):
        for response in (
            metered(FLASH_CLEAN, 7937),
            metered(FLASH_CLEAN, 7936, reason="length"),
            completion(FLASH_CLEAN),
            metered({"read": []}),
        ):
            usage = Usage()
            with (
                self.subTest(response=response),
                patch(
                    "pilot.model.send", side_effect=[metered({"read": []}, 256), response]
                ) as send,
                self.assertRaises(ReviewError),
            ):
                self.review_profile(FLASH, usage)
            self.assertIn('"stage": "verdict"', usage.diagnostic)
            self.assertEqual(send.call_count, 2)
            self.assertIn("Review incomplete", self.review)
            self.assertNotIn("🟢 PASS", self.review)

    def test_large_mixed_change_keeps_every_reviewable_line_for_the_verdict(self):
        # A short selection is never the evidence for a review, even when it requests nothing.
        for i in range(13):
            count = 29 if i < 6 else 28
            rows = [
                sign + value * 88 for sign, value in (("-", "a"), ("+", "b")) for _ in range(count)
            ]
            self.files.insert(
                0,
                dict(
                    self.files[-1],
                    filename=f"labels/{i}.txt",
                    additions=count,
                    deletions=count,
                    patch=f"@@ -10,{count} +10,{count} @@\n" + "\n".join(rows),
                ),
            )
        for i in range(8):
            self.files.append(
                {"filename": f"image{i}.png", "additions": 0, "deletions": 0, "status": "modified"}
            )
        self.pr.update(changed_files=22, additions=371, deletions=371)
        final = dict(FLASH_CLEAN, findings=[dict(FINDING, change_id=742)])
        with patch(
            "pilot.model.send", side_effect=[metered({"read": []}, 7), metered(final)]
        ) as send:
            self.review_profile(FLASH)
        first, last = map(payload, send.call_args_list)
        self.assertEqual(len(first["candidates"]), 15)
        self.assertLessEqual(sum(len(c["sample"]) for c in first["changes"]), 8000)
        self.assertGreater(sum(len(p["patch"]) for p in last["patches"]), 66000)
        self.assertEqual((last["change_count"], last["omitted_file_count"]), (742, 8))
        self.assertIn("[742]+    return price + refund", last["patches"][-1]["patch"])
        self.assertIn("🔴 BLOCK", self.review)
        self.assertIn("src/total.py:2 (new)", self.review)
        self.assertIn("14 of 22", self.review)

    def test_revoked_access_after_empty_selection_blocks_verdict_and_publication(self):
        def revoke(*args, **kwargs):
            self.actor["permission"] = "read"
            return metered({"read": []})

        with patch("pilot.model.send", side_effect=revoke) as send, self.assertRaises(ReviewError):
            self.review_profile(FLASH)
        send.assert_called_once()
        self.assertEqual(self.writes, [])

    def test_wire_examples_distinguish_flash_from_other_profiles(self):
        for flash in (False, True):
            text = review_instructions(flash)
            self.assertNotIn("{{checked_example}}", text)
            example = json.JSONDecoder().raw_decode(text[text.index('{\n  "findings"') :])[0]
            if flash:
                self.assertEqual(set(example["checked"]), set(AREAS))
                self.assertEqual([k for k, v in example["checked"].items() if v], ["security"])
            else:
                self.assertEqual(example["checked"][0]["area"], "security")
        with patch("pilot.model.TEMPLATE") as template:
            for wrong in ("no example", "{{checked_example}}" * 2):
                template.read_text.return_value = wrong
                with self.assertRaisesRegex(ReviewError, "Invalid review template"):
                    review_instructions(True)

    def test_empty_broken_and_repeated_slots_fail_without_repair_or_retry(self):
        duplicate = json.dumps(FLASH_CLEAN).replace(
            '"security": null', '"security": "private-marker", "security": null'
        )
        for answer, reason in (
            (dict(FLASH_CLEAN, checked=NO_CHECKS), "No findings, questions or verified areas"),
            (duplicate, "Ambiguous model response"),
            (dict(FLASH_CLEAN, checked={}), "Invalid review area fields"),
            (dict(FLASH_CLEAN, checked=dict(NO_CHECKS, extra=None)), "Invalid review area fields"),
            (CLEAN, "Invalid review area fields"),
            (dict(FLASH_CLEAN, checked=dict(NO_CHECKS, security=False)), "Invalid review fields"),
            (dict(FLASH_CLEAN, checked=dict(NO_CHECKS, testing="")), "Invalid review fields"),
        ):
            usage = Usage()
            with (
                self.subTest(reason=reason),
                patch(
                    "pilot.model.send", side_effect=[metered({"read": []}), metered(answer)]
                ) as send,
                self.assertRaisesRegex(ReviewError, reason),
            ):
                self.review_profile(FLASH, usage)
            self.assertEqual(send.call_count, 2)
            self.assertIn("⚪ INCOMPLETE", self.review)
            self.assertIn(reason, usage.diagnostic)
            self.assertNotIn("private-marker", self.review + usage.summary())
            self.assertNotIn("🟢", self.review)

    def test_null_slots_do_not_create_passes_or_hide_questions_and_findings(self):
        for i, (details, expected) in enumerate(
            (
                ({"questions": [QUESTION]}, "🟡 CAUTION"),
                ({"findings": [FINDING]}, "🔴 BLOCK"),
            )
        ):
            self.pr["title"] += str(i)
            result = dict(FLASH_CLEAN, checked=NO_CHECKS, **details)
            with patch("pilot.model.send", side_effect=[metered({"read": []}), metered(result)]):
                self.review_profile(FLASH)
            self.assertIn(expected, self.review)
            self.assertNotIn("🟢", self.review)
            self.assertNotIn("| Maintainability |", self.review)

    def test_other_profiles_still_reject_duplicate_areas(self):
        with (
            patch(
                "pilot.model.send",
                return_value=completion(dict(CLEAN, checked=CLEAN["checked"] * 2)),
            ),
            self.assertRaisesRegex(ReviewError, "Duplicate checked area"),
        ):
            self.review_profile("go/muse-ember-1.1")
        self.assertIn("⚪ INCOMPLETE", self.review)

    def test_only_flash_can_select_and_only_before_the_verdict(self):
        for profile, used in [(SOL, 0), ("go/muse-ember-1.1", 0), (FLASH, 1)]:
            provider = Provider.select({"REVIEW_PROFILE": profile})
            with self.subTest(profile=profile), self.assertRaisesRegex(ReviewError, "No context"):
                provider.request(
                    "sample",
                    "template",
                    "{}",
                    "test",
                    change_count=1,
                    selection_count=1,
                    used_output=used,
                )
        for invalid in [None, -1, 257, False, 3.5]:
            with (
                self.subTest(invalid=invalid),
                self.assertRaisesRegex(ReviewError, "output budget"),
            ):
                Provider.select({"REVIEW_PROFILE": FLASH}).output_limit(invalid)

    def test_selection_that_cannot_be_read_never_falls_back_to_partial_evidence(self):
        usage = Usage()
        with (
            patch("pilot.model.send", return_value=metered({"read": [2]})) as send,
            patch(
                "pilot.context.Context.read", side_effect=ReviewError("Missing declared context")
            ) as fetch,
            self.assertRaisesRegex(ReviewError, "Missing declared"),
        ):
            self.review_profile(FLASH, usage)
        fetch.assert_called_once_with(["src/total.py"])
        send.assert_called_once()
        self.assertIn('"stage": "context"', usage.diagnostic)
        self.assertIn("Review incomplete", self.review)

    def test_flash_only_tuning_and_truncation(self):
        for provider in (
            Provider.select({"REVIEW_PROFILE": "go/deepseek-v4.1-flash-preview"}),
            Provider("openai", "https://example.invalid", "deepseek-v4.1-flash"),
        ):
            body = provider.request("sample", "policy", "{}", "test", change_count=2)[2]
            self.assertNotIn("reasoning_effort", body)
            self.assertNotIn("thinking", body)
            self.assertEqual(body["max_tokens"], 4096)
            self.assertNotIn("response_format", body)
        truncated = completion(CLEAN, reason="length")
        with patch("pilot.model.send", return_value=truncated) as send:
            with self.assertRaisesRegex(ReviewError, "output token limit"):
                self.review_profile(FLASH)
            send.assert_called_once()
            self.assertIn("Review incomplete", self.review)
            self.assertNotIn("No findings", self.review)

    def test_flash_schema_never_replaces_local_checks(self):
        for invalid in [
            {"read": ["not-advertised"]},
            {"read": ["rules.md"]},
            {"read": [True]},
            {"read": [1, 1]},
            {"read": [1.0]},
            {"read": [0]},
            {"read": [3]},
            {"read": [], "verdict": "pass"},
            '{"read":[1],"read":[]}',
            CLEAN,
        ]:
            usage = Usage()
            with (
                self.subTest(invalid=invalid),
                patch("pilot.model.send", return_value=metered(invalid)) as send,
                patch("pilot.context.Context.read") as fetch,
            ):
                with self.assertRaises(ReviewError):
                    self.review_profile(FLASH, usage)
                fetch.assert_not_called()
                send.assert_called_once()
                self.assertIn('"stage": "selection"', usage.diagnostic)
                self.assertIn("Review incomplete", self.review)
        for invalid in [
            {"read": [1]},
            {**FLASH_CLEAN, "findings": [dict(FINDING, line=999)]},
            {**CLEAN, "checked": "<!-- misleading -->"},
            {"findings": [], "checked": "all good"},
        ]:
            with patch(
                "pilot.model.send", side_effect=[metered({"read": [1]}), metered(invalid)]
            ) as send:
                with self.assertRaises(ReviewError):
                    self.review_profile(FLASH)
                self.assertEqual(send.call_count, 2)
                self.assertIn("Review incomplete", self.review)

    def test_enforcement_before_model_and_before_extra_context(self):
        self.guard.side_effect = [ReviewError("Denied"), None, ReviewError("Denied")]
        read = metered({"read": [1]}, 31)
        with patch("pilot.model.send", return_value=read) as send:
            with self.assertRaisesRegex(ReviewError, "Denied"):
                self.review_profile(FLASH)
            send.assert_not_called()
            with self.assertRaisesRegex(ReviewError, "Denied"):
                self.review_profile(FLASH)
            self.assertEqual(send.call_count, 1)
            self.assertIn("Review incomplete", self.review)

    def test_flash_requires_one_disposition_per_previous_item_in_the_verdict(self):
        with patch(
            "pilot.model.send",
            side_effect=[metered({"read": []}), metered(dict(FLASH_CLEAN, findings=[FINDING]))],
        ) as send:
            self.review_profile(FLASH)
            initial = send.call_args.args[3]["response_format"]["json_schema"]["schema"]
        self.pr["head"]["sha"] = "7" * 40
        read = metered({"read": [1]})
        final = metered(dict(FLASH_CLEAN, follow_up=[FIXED]))
        with patch("pilot.model.send", side_effect=[read, final]) as send:
            self.review_profile(FLASH)
        selector, verdict = send.call_args_list
        self.assertNotIn("follow_up", json.dumps(selector.args[3]))
        self.assertTrue(payload(verdict)["previous_report"])
        body = verdict.args[3]
        answer = body["response_format"]["json_schema"]["schema"]
        fields = answer["properties"]["findings"]["items"]["properties"]
        self.assertEqual(fields["change_id"], {"type": "integer", "minimum": 1, "maximum": 2})
        self.assertTrue({"path", "side", "line"}.isdisjoint(fields))
        notes = answer["properties"]["follow_up"]
        self.assertEqual((notes["minItems"], notes["maxItems"]), (1, 1))
        self.assertEqual(notes["items"]["properties"]["id"]["maximum"], 1)
        self.assertIn("exactly 1", body["messages"][0]["content"])
        self.assertEqual(initial["properties"]["follow_up"]["maxItems"], 0)

    def test_responses_api_keeps_effort_separate_and_does_not_store_input(self):
        usage = Usage()
        with patch("pilot.model.send", return_value=response(CLEAN)) as send:
            self.review_profile(SOL, usage)
            self.assertIn("No findings", self.review)
            self.assertIn("Already reviewed", self.review_profile(SOL))
            self.review_profile("openai/gpt-6.2-sol/medium")
        self.assertEqual((usage.calls, usage.inputs, usage.outputs), (1, 126, 38))
        self.guard.assert_not_called()
        for call, effort in zip(send.call_args_list, ["high", "medium"], strict=True):
            method, url, headers, body = call.args
            self.assertEqual((method, url), ("POST", OPENAI + "/responses"))
            self.assertEqual(headers, {"Authorization": "Bearer model-only"})
            self.assertEqual(body["model"], "gpt-6.2-sol")
            self.assertEqual(body["reasoning"], {"effort": effort})
            self.assertIs(body["store"], False)
            self.assertEqual(body["text"]["format"]["type"], "json_object")
            self.assertIn("JSON", body["input"].splitlines()[0])
            self.assertEqual(body["max_output_tokens"], 4096)

    def test_reject_refusal_incomplete_tool_calls_and_ambiguous_responses(self):
        provider = Provider.select({"REVIEW_PROFILE": SOL})
        valid = response(CLEAN)
        answer = valid["output"][-1]
        for changes in [
            {"output": [{"type": "function_call"}, answer]},
            {"output": [answer, answer]},
            {"output": [dict(answer, content=[{"type": "refusal"}])]},
            {"output": [dict(answer, status="incomplete")]},
            {"status": "incomplete"},
            {"error": {"code": "refused"}},
            {"incomplete_details": {"reason": "limit"}},
        ]:
            with self.assertRaises(ReviewError):
                provider.text({**valid, **changes})
        go = Provider.select({"REVIEW_PROFILE": FLASH})
        for key in ["refusal", "tool_calls", "function_call"]:
            result = deepcopy(completion(CLEAN))
            result["choices"][0]["message"][key] = "unexpected"
            with self.assertRaises(ReviewError):
                go.text(result)

    def test_invalid_profile_missing_secret_and_quota_cannot_switch_services(self):
        with patch("pilot.model.send", side_effect=RequestError(429)) as send:
            for value in [
                "openai/gpt-6.2-sol-high",
                "go/",
                "go/https://private",
                "go/m\n",
                "openai/gpt/none",
                "Go/model",
                "other/model",
            ]:
                with self.assertRaises(ReviewError):
                    self.review_profile(value)
            with self.assertRaises(ReviewError):
                self.review_profile(FLASH, REVIEW_API_KEY="")
            send.assert_not_called()
            for profile in [FLASH, SOL]:
                with self.assertRaises(RequestError):
                    self.review_profile(profile)
                self.assertIn("Review incomplete", self.review)
                self.assertNotIn("No findings", self.review)
            self.assertEqual(
                [call.args[1] for call in send.call_args_list],
                [GO + "/chat/completions", OPENAI + "/responses"],
            )
