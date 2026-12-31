"""Opt-in contract checks. Only pinned public fixtures are fetched. No live service credentials."""

import hashlib
import json
import unittest
from copy import deepcopy
from pathlib import Path
from urllib.request import urlopen

import yaml
from anthropic.types import Message
from jsonschema import Draft202012Validator
from openai.types.chat import ChatCompletion
from openai.types.chat.completion_create_params import (
    CompletionCreateParamsNonStreaming,
)
from openai.types.responses import Response
from openai.types.responses.response_create_params import (
    ResponseCreateParamsNonStreaming,
)
from openapi_schema_validator import OAS30Validator
from pydantic import TypeAdapter

from pilot.access import from_event
from pilot.providers import Provider
from pilot.worker import run

from .support import CLEAN, FINDING, FIXED, HEAD, QUESTION, PilotCase, completion, event
from .test_profiles import FLASH, FLASH_CLEAN, NO_CHECKS, SOL, response

API = "github/rest-api-description/969698b2f8d0d511d3ed208a3868d0772d4f5df6"
EXAMPLES = (
    "octokit/webhooks/aa80c24a3f55354465b8b1438d33dd5602956d0d/payload-examples/api.github.com"
)


class WorkflowTests(unittest.TestCase):
    def test_only_trusted_controller_code_receives_credentials(self):
        path = Path(__file__).resolve().parents[1] / "examples/controller/review-pilot.yml"
        workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
        self.assertEqual(set(workflow["on"]["workflow_dispatch"]["inputs"]), {"job", "group"})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(workflow["concurrency"]["cancel-in-progress"], "false")
        job = workflow["jobs"]["review"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.event.repository.private == true", job["if"])
        self.assertEqual(job["environment"], "review-pilot")
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        checkout, claim, token, worker = job["steps"]
        self.assertRegex(checkout["uses"], r"^actions/checkout@[a-f0-9]{40}$")
        self.assertEqual(checkout["with"], {"persist-credentials": "false"})
        self.assertEqual(claim["run"], "python3 -m pilot.claim")
        self.assertEqual(claim["env"]["REVIEW_ACCESS_FILE"], "review-access.json")
        self.assertRegex(token["uses"], r"^actions/create-github-app-token@[a-f0-9]{40}$")
        self.assertEqual(token["with"]["repositories"], "${{ steps.request.outputs.repo }}")
        self.assertEqual(token["with"]["owner"], "${{ steps.request.outputs.owner }}")
        self.assertEqual(
            {k: v for k, v in token["with"].items() if k.startswith("permission-")},
            {"permission-contents": "read", "permission-pull-requests": "write"},
        )
        self.assertEqual(worker["run"], "python3 -m pilot.worker")
        self.assertEqual(
            {key for key, value in worker["env"].items() if "secrets" in value}, {"REVIEW_API_KEY"}
        )
        self.assertEqual(worker["env"]["REVIEW_PROFILE"], "${{ vars.REVIEW_PROFILE }}")
        self.assertEqual(
            worker["env"]["REVIEW_API_KEY"],
            "${{ secrets[startsWith(vars.REVIEW_PROFILE, 'go/') && 'OPENCODE_GO_API_KEY' || "
            "startsWith(vars.REVIEW_PROFILE, 'openai/') && 'OPENAI_API_KEY' || 'REVIEW_API_KEY'] }}",
        )


def fixture(path, digest):
    with urlopen("https://raw.githubusercontent.com/" + path, timeout=45) as response:
        content = response.read()
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError("Fixture digest mismatch")
    return json.loads(content)


class ContractTests(PilotCase):
    @classmethod
    def setUpClass(cls):
        cls.spec = fixture(
            API + "/descriptions/api.github.com/api.github.com.json",
            "4dce9e1717057156657c7206ad42bff60f6ca1e6982a4525d75ad5fcc2f1ceb3",
        )
        cls.comment = fixture(
            EXAMPLES + "/issue_comment/created.with-installation.payload.json",
            "24dae0733b238d915ff53c53e54c07fa521433533cb4dd78ea2f2a12f0e10f34",
        )
        cls.label = fixture(
            EXAMPLES + "/pull_request/labeled.with-organization.payload.json",
            "02b14d8f6c621aa51a7bee946e3440bd140caf07433b0787ba14a56876f9e4d2",
        )

    def validator(self, body):
        schema = body["content"]["application/json"]["schema"]
        return OAS30Validator(dict(schema, components=self.spec["components"]))

    def operation(self, path, method):
        return self.spec["paths"]["/repos/{owner}/{repo}" + path][method]

    def example(self, name):
        return deepcopy(self.spec["components"]["examples"][name]["value"])

    def test_published_webhooks(self):
        # Specialize the issue to a PR conversation and supply the two explicit triggers.
        comment, label = deepcopy(self.comment), deepcopy(self.label)
        comment["issue"]["pull_request"] = {
            key: label["pull_request"][key] for key in ("url", "html_url", "diff_url", "patch_url")
        }
        comment["comment"]["body"] = "/review"
        label["label"]["name"] = "ai-review"
        # These fields became required after the Octokit examples were published.
        # Exercise the object form of nullable archived_by (the published allOf references a User).
        for item in [label["label"], *label["pull_request"]["labels"]]:
            item.update(archived_at="2025-08-01T00:00:00Z", archived_by=label["sender"])
        for side in ("base", "head"):
            label["pull_request"][side]["repo"].setdefault("has_discussions", False)
        for key, kind, payload in [
            ("issue-comment-created", "issue_comment", comment),
            ("pull-request-labeled", "pull_request", label),
        ]:
            validator = self.validator(self.spec["x-webhooks"][key]["post"]["requestBody"])
            validator.validate(payload)
            ticket = from_event(kind, payload)
            self.assertEqual(ticket.actor_id, payload["sender"]["id"])
            self.assertEqual(ticket.installation, payload["installation"]["id"])
            self.assertEqual(ticket.repo_id, payload["repository"]["id"])
            self.enroll(ticket)
            self.assertEqual(self.deliver(payload, kind), 202)
            self.assertFalse(validator.is_valid({}))

    def test_dispatch_and_post_patch_payloads(self):
        self.deliver(event())
        dispatch = self.operation("/actions/workflows/{workflow_id}/dispatches", "post")
        dispatch_validator = self.validator(dispatch["requestBody"])
        dispatch_validator.validate(self.dispatches[0])
        self.assertFalse(dispatch_validator.is_valid({"inputs": {}}))
        self.assertIn("204", dispatch["responses"])
        self.run_worker()
        self.pr["head"]["sha"] = "2" * 40
        self.run_worker()
        for write, path, status in [
            (self.writes[0], "/issues/{issue_number}/comments", "201"),
            (self.writes[1], "/issues/comments/{comment_id}", "200"),
        ]:
            op = self.operation(path, write[0].lower())
            request = self.validator(op["requestBody"])
            request.validate(write[2])
            self.assertFalse(request.is_valid({}))
            response = self.validator(op["responses"][status])
            response.validate(dict(self.example("issue-comment"), **write[2]))
            self.assertFalse(response.is_valid({"body": "missing identity"}))

    def test_worker_reads_validated_github_responses(self):
        pr = self.example("pull-request")
        pr["base"]["repo"].update(self.pr["base"]["repo"])
        pr["base"].update(ref="main", sha=self.pr["base"]["sha"])
        pr["head"]["sha"] = HEAD
        pr.update({k: v for k, v in self.pr.items() if k not in ("head", "base")})
        pr.update(labels=[], requested_teams=[])
        actor = self.example(
            "repository-collaborator-permission-response-if-user-has-admin-permissions"
        )
        actor["user"].update(self.actor["user"], role_name="admin")
        command = self.example("issue-comment")
        command["user"].update(self.command["user"])
        command.update(id=61, body="/review", issue_url=self.command["issue_url"])
        file = dict(self.example("diff-entry-items")[0], **self.files[0])
        for path, actual, data in [
            ("/pulls/{pull_number}", "/pulls/7", pr),
            ("/collaborators/{username}/permission", "/collaborators/reviewer/permission", actor),
            ("/pulls/{pull_number}/files", "/pulls/7/files?per_page=100", [file]),
            ("/issues/comments/{comment_id}", "/issues/comments/61", command),
        ]:
            self.validator(self.operation(path, "get")["responses"]["200"]).validate(data)
            self.github[actual] = data
        for path, data in self.github.items():
            if path.startswith("/git/"):
                part = path.split("/")[2]
                name, param = {
                    "trees": ("git-tree", "tree_sha"),
                    "blobs": ("blob", "file_sha"),
                    "commits": ("git-commit", "commit_sha"),
                }[part]
                full = dict(self.example(name), **data)
                if part == "commits":
                    full["tree"] = dict(self.example(name)["tree"], **data["tree"])
                op = self.operation("/git/" + part + "/{" + param + "}", "get")
                self.validator(op["responses"]["200"]).validate(full)
                self.github[path] = full
        self.run_worker()
        self.assertIn("No findings", self.review)

    def test_sdk_validated_responses(self):
        for fmt, model in [("openai", ChatCompletion), ("anthropic", Message)]:
            response = model.model_validate(completion(CLEAN, fmt=fmt))
            self.responses.append(response.model_dump(mode="json"))
            run(self.ticket, {**self.env, "REVIEW_FORMAT": fmt})
            self.assertIn("No findings", self.review)
        self.assertEqual(len(self.prompts), 2)

    def test_flash_chat_completions_request_and_response(self):
        provider = Provider.select({"REVIEW_PROFILE": FLASH})
        for params, maximum in [
            ({}, 8192),
            ({"selection_count": 2}, 256),
            ({"used_output": 256}, 7936),
        ]:
            *_, body = provider.request("fake", "system", "{}", "session", change_count=2, **params)
            # DeepSeek's extension is an extra_body field, outside the OpenAI TypedDict.
            # https://api-docs.deepseek.com/guides/thinking_mode/
            self.assertEqual(body.pop("thinking"), {"type": "disabled"})
            self.assertNotIn("reasoning_effort", body)
            checked = TypeAdapter(CompletionCreateParamsNonStreaming).validate_python(body)
            self.assertEqual(checked["max_tokens"], maximum)
        validated = ChatCompletion.model_validate(completion(FLASH_CLEAN)).model_dump(mode="json")
        self.assertEqual(json.loads(provider.text(validated)), FLASH_CLEAN)

    def test_flash_selection_only_accepts_bounded_numeric_ids(self):
        provider = Provider.select({"REVIEW_PROFILE": FLASH})
        for count in (1, 2, 17, 110):
            *_, body = provider.request(
                "fake",
                "secret report template",
                "{}",
                "session",
                change_count=0,
                selection_count=count,
            )
            self.assertNotIn("secret report template", str(body))
            checked = TypeAdapter(CompletionCreateParamsNonStreaming).validate_python(body)
            schema = checked["response_format"]["json_schema"]["schema"]
            Draft202012Validator.check_schema(schema)
            self.assertNotIn("uniqueItems", schema["properties"]["read"])
            validator = Draft202012Validator(schema)
            validator.validate({"read": []})
            validator.validate({"read": [count]})
            validator.validate({"read": list(range(1, min(3, count) + 1))})
            for bad in (
                CLEAN,
                {},
                {"read": [False]},
                {"read": ["rules.md"]},
                {"read": [0]},
                {"read": [count + 1]},
                {"read": [1, 2, 3, 4]},
                dict(CLEAN, read=[]),
            ):
                self.assertFalse(validator.is_valid(bad))

    def test_flash_verdict_never_allows_a_read(self):
        provider = Provider.select({"REVIEW_PROFILE": FLASH})
        for used in (0, 18):
            *_, body = provider.request(
                "fake", "system", "{}", "session", change_count=2, used_output=used
            )
            checked = TypeAdapter(CompletionCreateParamsNonStreaming).validate_python(body)
            schema = checked["response_format"]["json_schema"]["schema"]
            Draft202012Validator.check_schema(schema)
            validator = Draft202012Validator(schema)
            self.assertEqual(set(schema["properties"]["checked"]["required"]), set(NO_CHECKS))
            validator.validate(FLASH_CLEAN)
            validator.validate(dict(FLASH_CLEAN, checked=NO_CHECKS, questions=[QUESTION]))
            validator.validate(dict(FLASH_CLEAN, findings=[FINDING]))
            validator.validate(dict(FLASH_CLEAN, findings=[dict(FINDING, change_id=1)]))
            validator.validate(dict(FLASH_CLEAN, questions=[QUESTION]))
            self.assertFalse(validator.is_valid(dict(FLASH_CLEAN, follow_up=[FIXED])))
            *_, repeat = provider.request(
                "fake",
                "system",
                "{}",
                "session",
                change_count=2,
                used_output=used,
                previous_count=1,
            )
            recheck = Draft202012Validator(repeat["response_format"]["json_schema"]["schema"])
            recheck.validate(dict(FLASH_CLEAN, follow_up=[FIXED]))
            self.assertFalse(recheck.is_valid(FLASH_CLEAN))
            self.assertFalse(recheck.is_valid(dict(FLASH_CLEAN, follow_up=[dict(FIXED, id=2)])))
            for bad in [
                {"read": [1]},
                {"read": ["secret.txt"]},
                {"read": []},
                {"read": ["policy.md"] * 4},
                dict(FLASH_CLEAN, read=["policy.md"]),
                dict(FLASH_CLEAN, findings=[{}]),
                dict(FLASH_CLEAN, findings=[dict(FINDING, line=0)]),
                dict(FLASH_CLEAN, findings=[dict(FINDING, change_id=0)]),
                dict(FLASH_CLEAN, findings=[dict(FINDING, change_id=3)]),
                dict(FLASH_CLEAN, findings=[dict(FINDING, change_id=True)]),
                dict(FLASH_CLEAN, findings=[dict(FINDING, change_id="2")]),
                dict(
                    FLASH_CLEAN, findings=[dict(FINDING, path="src/total.py", line=2, side="new")]
                ),
                dict(FLASH_CLEAN, findings=[FINDING] * 6),
                CLEAN,
                dict(FLASH_CLEAN, checked={}),
                dict(FLASH_CLEAN, checked=dict(NO_CHECKS, unknown=None)),
                dict(FLASH_CLEAN, checked=dict(NO_CHECKS, ux=True)),
                dict(FLASH_CLEAN, checked=dict(NO_CHECKS, ux="x" * 501)),
                dict(FLASH_CLEAN, questions=[QUESTION] * 4),
                dict(FLASH_CLEAN, findings=[dict(FINDING, area="misc")]),
                dict(FLASH_CLEAN, risk_basis="unknown"),
                dict(FLASH_CLEAN, blast_radius=""),
                dict(FLASH_CLEAN, follow_up=[dict(FIXED, status="ignored")]),
                dict(FLASH_CLEAN, verdict="pass"),
            ]:
                self.assertFalse(validator.is_valid(bad))

    def test_responses_sdk_request_and_response(self):
        provider = Provider.select({"REVIEW_PROFILE": SOL})
        *_, body = provider.request("fake", "system", "{}", "session", change_count=2)
        TypeAdapter(ResponseCreateParamsNonStreaming).validate_python(body)
        validated = Response.model_validate(response(CLEAN)).model_dump(mode="json")
        self.assertEqual(json.loads(provider.text(validated)), CLEAN)


if __name__ == "__main__":
    unittest.main()
