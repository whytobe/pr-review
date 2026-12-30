"""One operator-configured provider. The model can ask for one bounded context round."""

import json
import uuid
from dataclasses import dataclass
from pathlib import Path

from .context import DIFF_LIMIT, HEAD_TEXT_LIMIT, MAX_CONTEXT, MAX_READS, RULES
from .go import confirm_go
from .providers import Provider
from .transport import ReviewError, send

TEMPLATE = Path(__file__).resolve().parents[1] / "prompts" / "pilot.md"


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
        return result


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ReviewError("Ambiguous model response")
    return result


def line_ranges(numbers):
    ranges = []
    for number in sorted(numbers):
        if ranges and number == ranges[-1][1] + 1:
            ranges[-1][1] = number
        else:
            ranges.append([number, number])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)


def annotated_patches(context):
    """Use spare diff space to distinguish valid citations from nearby evidence."""
    remaining = DIFF_LIMIT - sum(len(item["patch"]) for item in context.patches)
    patches = []
    for item in context.patches:
        lines = context.lines[item["path"]]
        cite = {
            side: line_ranges(n for kind, n in lines if kind == side) for side in ("new", "old")
        }
        cost = len(json.dumps({"cite": cite}, separators=(",", ":")))
        if cost <= remaining:
            item = dict(item, cite=cite)
            remaining -= cost
        patches.append(item)
    return patches


def predict(data, provider, key, session, usage):
    # A context request has nonzero output. Never give it a second full allowance
    # when the provider omits usage or supplies an invalid count.
    used_output = 0 if not usage.calls else (usage.outputs or None)
    data["output_tokens_remaining"] = provider.output_limit(used_output)
    url, headers, body = provider.request(
        key,
        TEMPLATE.read_text(encoding="utf-8"),
        json.dumps(data, ensure_ascii=False, separators=(",", ":")),
        session,
        used_output=used_output,
        available_files=data["available_files"],
        previous_count=len(data["previous_report"].splitlines()),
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
    return result


def analyze(context, pr, previous, config, check_access, usage):
    if not context.patches:
        raise ReviewError("No complete text patches")
    provider = Provider.select(config)
    session = str(uuid.uuid4())
    body = pr["body"] or ""
    available = sorted((set(context.blobs) | set(context.declared)) - {RULES})
    data = {
        "title": pr["title"],
        "description": body[:8000],
        "description_truncated": len(body) > 8000,
        "repository_guidance": context.rules,
        "patches": annotated_patches(context),
        "omitted_file_count": len(getattr(context, "omitted", {})),
        "previous_report": previous[:5000],
        "available_files": available,
        "context_budget": {
            "files": min(len(available), MAX_READS),
            "bytes": MAX_CONTEXT if available else 0,
            "per_changed_file": HEAD_TEXT_LIMIT if context.blobs else 0,
        },
    }

    def request_review():
        key = config["REVIEW_API_KEY"]
        if provider.dialect == "go":
            confirm_go(provider.model, key, session)
        check_access()
        return predict(data, provider, key, session, usage)

    result = request_review()
    if set(result) == {"read"}:
        # Do not fetch any more PR content when no validated second call is possible.
        provider.output_limit(usage.outputs or None)
        data["files"] = context.read(result["read"])
        data["available_files"] = []
        data["context_budget"] = {"files": 0, "bytes": 0, "per_changed_file": 0}
        result = request_review()
        if set(result) == {"read"}:
            raise ReviewError("No context rounds remain")
    return result
