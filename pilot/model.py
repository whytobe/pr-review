"""One operator-configured provider. The model can ask for one bounded context round."""

import json
from dataclasses import dataclass
from pathlib import Path

from scripts.review import build_request, extract_text

from .context import RULES
from .transport import ReviewError, endpoint, send

TEMPLATE = Path(__file__).resolve().parents[1] / "prompts" / "pilot.md"


@dataclass
class Usage:
    calls: int = 0
    reported: int = 0
    inputs: int = 0
    outputs: int = 0

    def record(self, response, fmt):
        usage = response.get("usage") if isinstance(response, dict) else None
        if not isinstance(usage, dict):
            return
        keys = (
            ("prompt_tokens", "completion_tokens")
            if fmt == "openai"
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
        return (
            f"AI requests attempted · {self.calls}. Usage reported for {self.reported} · {counts}."
        )


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ReviewError("Ambiguous model response")
    return result


def predict(data, config, usage):
    fmt = config["REVIEW_FORMAT"]
    if (
        fmt not in {"openai", "anthropic"}
        or not config["REVIEW_MODEL"]
        or not config["REVIEW_API_KEY"]
    ):
        raise ReviewError("Missing central AI configuration")
    url, headers, body = build_request(
        fmt,
        endpoint(config["REVIEW_BASE_URL"]),
        config["REVIEW_API_KEY"],
        config["REVIEW_MODEL"],
        TEMPLATE.read_text(encoding="utf-8"),
        json.dumps(data, ensure_ascii=False),
        4096,
    )
    # Standard provider dialect only. A validation error must not trigger a second paid call.
    body.pop("chat_template_kwargs", None)
    usage.calls += 1
    response = send("POST", url, headers, body, timeout=120, limit=512_000)
    usage.record(response, fmt)
    try:
        if fmt == "openai":
            complete = response["choices"][0]["finish_reason"] == "stop"
        else:
            complete = response["stop_reason"] == "end_turn"
        if not complete:
            raise ReviewError("Model response incomplete")
        result = json.loads(extract_text(fmt, response), object_pairs_hook=unique_fields)
    except (TypeError, KeyError, ValueError, AttributeError, IndexError) as exc:
        raise ReviewError("Invalid model response") from exc
    if not isinstance(result, dict):
        raise ReviewError("Expected a structured review")
    return result


def analyze(context, pr, previous, config, check_access, usage):
    body = pr["body"] or ""
    data = {
        "title": pr["title"],
        "description": body[:8000],
        "description_truncated": len(body) > 8000,
        "repository_guidance": context.rules,
        "patches": context.patches,
        "previous_report": previous[:5000],
        "available_files": sorted((set(context.blobs) | set(context.declared)) - {RULES}),
    }
    check_access()
    result = predict(data, config, usage)
    if set(result) == {"read"}:
        data["files"] = context.read(result["read"])
        data["available_files"] = []
        check_access()
        result = predict(data, config, usage)
    return result
