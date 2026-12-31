"""Exercise the deployed profile, including denial, incomplete output and cache boundaries."""

import json
from copy import deepcopy
from unittest.mock import patch
from uuid import UUID

from pilot.model import Usage
from pilot.providers import GO, OPENAI, Provider
from pilot.transport import RequestError, ReviewError
from pilot.worker import run

from .support import CLEAN, FINDING, FIXED, PilotCase, completion

FLASH = "go/deepseek-v4.1-flash"
SOL = "openai/gpt-6.2-sol/high"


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
        read = completion({"read": ["rules.md"]})
        read["usage"] = {"prompt_tokens": 140, "completion_tokens": 1414}
        final = completion(dict(CLEAN, findings=[FINDING]))
        final["usage"] = {"prompt_tokens": 320, "completion_tokens": 150}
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
            (usage.calls, usage.reported, usage.inputs, usage.outputs), (2, 2, 460, 1564)
        )
        sessions = []
        for call, model, limit in zip(
            send.call_args_list,
            ["deepseek-v4.1-flash", "deepseek-v4.1-flash", "muse-ember-1.1"],
            [8192, 6778, 4096],
            strict=True,
        ):
            method, url, headers, body = call.args
            self.assertEqual((method, url), ("POST", GO + "/chat/completions"))
            self.assertEqual(headers["Authorization"], "Bearer model-only")
            self.assertIn("whytobe-pr-review", headers["User-Agent"])
            sessions.append(UUID(headers["x-opencode-session"]))
            self.assertEqual(body["model"], model)
            self.assertIn("follow_up", body["messages"][1]["content"].splitlines()[0])
            self.assertEqual(body["max_tokens"], limit)
            data = json.loads(body["messages"][1]["content"].split("\n", 1)[1])
            self.assertEqual(data["output_tokens_remaining"], limit)
            self.assertEqual(data["context_budget"]["files"], 0 if limit == 6778 else 2)
            if model == "deepseek-v4.1-flash":
                if limit == 8192:
                    self.assertEqual(body["reasoning_effort"], "low")
                    self.assertNotIn("thinking", body)
                else:
                    self.assertNotIn("reasoning_effort", body)
                    self.assertEqual(body["thinking"], {"type": "disabled"})
                self.assertEqual(body["response_format"]["type"], "json_schema")
                contract = body["response_format"]["json_schema"]
                self.assertIs(contract["strict"], True)
                schema = contract["schema"]
                if len(sessions) == 1:
                    _, read = schema["anyOf"]
                    self.assertEqual(
                        read["properties"]["read"]["items"]["enum"], ["rules.md", "src/total.py"]
                    )
                else:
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
        for count in (None, False, "42", 0, -1, 8192, 9000):
            read = completion({"read": ["rules.md"]})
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
            {**CLEAN, "findings": [dict(FINDING, line=999)]},
            {**CLEAN, "checked": "<!-- misleading -->"},
            {"findings": [], "checked": "all good"},
        ]:
            with patch("pilot.model.send", return_value=completion(invalid)) as send:
                with self.assertRaises(ReviewError):
                    self.review_profile(FLASH)
                send.assert_called_once()
                self.assertIn("Review incomplete", self.review)
        read = completion({"read": ["rules.md"]})
        read["usage"] = {"prompt_tokens": 30, "completion_tokens": 45}
        with patch("pilot.model.send", return_value=read) as send:
            with self.assertRaises(ReviewError):
                self.review_profile(FLASH)
            self.assertEqual(send.call_count, 2)
            self.assertIn("Review incomplete", self.review)

    def test_enforcement_before_model_and_before_extra_context(self):
        self.guard.side_effect = [ReviewError("Denied"), None, ReviewError("Denied")]
        read = completion({"read": ["rules.md"]})
        read["usage"] = {"prompt_tokens": 100, "completion_tokens": 31}
        with patch("pilot.model.send", return_value=read) as send:
            with self.assertRaisesRegex(ReviewError, "Denied"):
                self.review_profile(FLASH)
            send.assert_not_called()
            with self.assertRaisesRegex(ReviewError, "Denied"):
                self.review_profile(FLASH)
            self.assertEqual(send.call_count, 1)
            self.assertIn("Review incomplete", self.review)

    def test_flash_requires_one_disposition_per_previous_item_in_both_turns(self):
        with patch(
            "pilot.model.send", return_value=completion(dict(CLEAN, findings=[FINDING]))
        ) as send:
            self.review_profile(FLASH)
            initial = send.call_args.args[3]["response_format"]["json_schema"]["schema"]["anyOf"][0]
        self.pr["head"]["sha"] = "7" * 40
        read = completion({"read": ["rules.md"]})
        read["usage"] = {"prompt_tokens": 50, "completion_tokens": 100}
        final = completion(dict(CLEAN, follow_up=[FIXED]))
        with patch("pilot.model.send", side_effect=[read, final]) as send:
            self.review_profile(FLASH)
        for call in send.call_args_list:
            body = call.args[3]
            schema = body["response_format"]["json_schema"]["schema"]
            answer = schema["anyOf"][0] if "anyOf" in schema else schema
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
