"""One operator-configured provider. The model can ask for one bounded context round."""

import json
import uuid
from dataclasses import dataclass
from pathlib import Path

from .assessment import AREAS, flash_coverage, selection_paths
from .citations import index_patches, resolve
from .context import HEAD_TEXT_LIMIT, MAX_CONTEXT, MAX_READS, RULES
from .go import confirm_go
from .providers import Provider
from .transport import ReviewError, send

TEMPLATE = Path(__file__).resolve().parents[1] / "prompts" / "pilot.md"
SELECTION_SAMPLE_CHARS = 8000


@dataclass
class Usage:
    calls: int = 0
    reported: int = 0
    inputs: int = 0
    outputs: int = 0
    billed: int = 0
    balance_usd: float = 0
    metered: int = 0
    allowance_usd: float = 0
    diagnostic: str = ""
    phase: str = ""

    def record(self, response, fmt):
        usage = response.get("usage") if isinstance(response, dict) else None
        if not isinstance(usage, dict):
            return
        if fmt == "go":
            extra = usage.get("opencode")
            extra = extra if isinstance(extra, dict) else {}
            amount = usage.get("cost")
            if (
                type(amount) in (float, int)
                and 0 <= amount < 1_000_000
                and extra.get("estimated") is not True
            ):
                self.billed += 1
                self.balance_usd += amount
            allowance = extra.get("allowance")
            if type(allowance) in (float, int) and 0 <= allowance < 1_000_000:
                self.metered += 1
                self.allowance_usd += allowance
        keys = (
            ("prompt_tokens", "completion_tokens")
            if fmt in ("openai", "go")
            else ("input_tokens", "output_tokens")
        )
        counts = [usage.get(key) for key in keys]
        if all(type(n) is int and n >= 0 for n in counts):
            self.reported += 1
            self.inputs += counts[0]
            self.outputs += counts[1]

    def summary(self):
        counts = (
            f"{self.inputs} input and {self.outputs} output tokens"
            if self.reported
            else "no token data"
        )
        result = (
            f"AI requests attempted · {self.calls}. Usage reported for {self.reported} · {counts}."
        )
        if self.billed:
            result += f" Go balance cost for {self.billed} · USD {self.balance_usd:.8f}."
        if self.metered:
            result += f" Go allowance for {self.metered} · USD {self.allowance_usd:.8f}."
        if self.diagnostic:
            result += "\n" + self.diagnostic
        return result


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ReviewError("Ambiguous model response")
    return result


def review_instructions(flash):
    template = TEMPLATE.read_text(encoding="utf-8")
    slot = "{{checked_example}}"
    if template.count(slot) != 1:
        raise ReviewError("Invalid review template")
    evidence = "The lookup remains scoped to the authenticated owner."
    if flash:
        example = dict.fromkeys(AREAS)
        example["security"] = evidence
    else:
        example = [{"area": "security", "evidence": evidence}]
    return template.replace(slot, json.dumps(example))


def selection_input(context, pr, available):
    """Sample only for file selection. The verdict always gets the original full patches."""
    share = SELECTION_SAMPLE_CHARS // len(context.patches)
    gap = "\n…\n"
    half = (share - len(gap)) // 2
    changes = []
    for item in context.patches:
        patch = item["patch"]
        truncated = len(patch) > share
        changes.append(
            {
                "path": item["path"],
                "sample": patch[:half] + gap + patch[-half:] if truncated else patch,
                "truncated": truncated,
            }
        )
    return {
        "title": pr["title"],
        "description_excerpt": (pr["body"] or "")[:1200],
        "changes": changes,
        "candidates": [
            {"id": i, "path": path, "revision": "head" if path in context.blobs else "base"}
            for i, path in enumerate(available, 1)
        ],
    }


def predict(data, provider, key, session, usage, selection_count=0):
    # A context request has nonzero output. Never give it a second full allowance
    # when the provider omits usage or supplies an invalid count.
    used_output = 0 if not usage.calls else (usage.outputs or None)
    limit = provider.output_limit(used_output, selection_count)
    data["output_tokens_remaining"] = limit
    url, headers, body = provider.request(
        key,
        "" if selection_count else review_instructions(provider.flash),
        json.dumps(data, ensure_ascii=False, separators=(",", ":")),
        session,
        change_count=0 if selection_count else data["change_count"],
        used_output=used_output,
        selection_count=selection_count,
        previous_count=0 if selection_count else len(data["previous_report"].splitlines()),
    )
    usage.calls += 1
    response = send("POST", url, headers, body, timeout=120, limit=512_000)
    usage.record(response, provider.dialect)
    try:
        result = json.loads(provider.text(response), object_pairs_hook=unique_fields)
    except (TypeError, KeyError, ValueError, AttributeError, IndexError) as exc:
        raise ReviewError("Invalid model response") from exc
    if not isinstance(result, dict):
        raise ReviewError("Expected a structured review")
    if provider.flash and (
        usage.reported != usage.calls or not 0 < usage.outputs - used_output <= limit
    ):
        raise ReviewError("Flash output budget unknown or exhausted")
    return result


def analyze(context, pr, previous, config, check_access, usage):
    if not context.patches:
        raise ReviewError("No complete text patches")
    provider = Provider.select(config)
    session = str(uuid.uuid4())
    body = pr["body"] or ""
    patches, locations = index_patches(context)
    available = sorted((set(context.blobs) | set(context.declared)) - {RULES})
    data = {
        "title": pr["title"],
        "description": body[:8000],
        "description_truncated": len(body) > 8000,
        "repository_guidance": context.rules,
        "patches": patches,
        "change_count": len(locations),
        "omitted_file_count": len(getattr(context, "omitted", {})),
        "previous_report": previous[:5000],
        "available_files": available,
        "context_budget": {
            "files": min(len(available), MAX_READS),
            "bytes": MAX_CONTEXT if available else 0,
            "per_changed_file": HEAD_TEXT_LIMIT if context.blobs else 0,
        },
    }

    def request_review(payload, selection_count=0):
        if provider.flash:
            usage.phase = "selection" if selection_count else "verdict"
        key = config["REVIEW_API_KEY"]
        if provider.dialect == "go":
            confirm_go(provider.model, key, session)
        check_access()
        return predict(payload, provider, key, session, usage, selection_count)

    if provider.flash:
        if available:
            request = selection_input(context, pr, available)
            request["context_budget"] = data["context_budget"]
            selection = request_review(request, len(available))
            paths = selection_paths(selection, available)
            if paths:
                usage.phase = "context"
                data["files"] = context.read(paths)
    else:
        result = request_review(data)
        if set(result) != {"read"}:
            return resolve(result, locations)
        data["files"] = context.read(result["read"])

    # A selector may request zero files. It can never supply the verdict.
    if available:
        data["available_files"] = []
        data["context_budget"] = {"files": 0, "bytes": 0, "per_changed_file": 0}
    result = request_review(data)
    if set(result) == {"read"}:
        raise ReviewError("No context rounds remain")
    if provider.flash:
        result = flash_coverage(result)
    return resolve(result, locations)
