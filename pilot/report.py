"""Render only validated review data. A failed or partial review cannot be clean."""

import html
import re

from .transport import ReviewError

MARKER = "<!-- on-demand-pr-review:v1 -->"
SEVERITIES = ("blocker", "important")
FIELDS = {
    "severity",
    "path",
    "side",
    "line",
    "origin",
    "scenario",
    "evidence",
    "impact",
    "fix",
    "test",
}


def review_schema(available_files):
    """Constrain generation. The checks below still own validation and publication."""

    def closed(**fields):
        return {
            "type": "object",
            "properties": fields,
            "additionalProperties": False,
            "required": list(fields),
        }

    def sequence(item, count):
        return {"type": "array", "items": item, "maxItems": count}

    text = {"type": "string", "minLength": 1, "maxLength": 500}
    issue = closed(
        severity={"type": "string", "enum": list(SEVERITIES)},
        path={"type": "string", "minLength": 1, "maxLength": 512},
        side={"type": "string", "enum": ["new", "old"]},
        line={"type": "integer", "minimum": 1},
        origin={"type": "string", "enum": ["introduced", "exposed"]},
        scenario=text,
        evidence=text,
        impact=text,
        fix=text,
        test=text,
    )
    answer = closed(
        findings=sequence(issue, 5),
        questions=sequence(text, 3),
        checked=text,
        follow_up={"type": "string", "maxLength": 500},
    )
    if not available_files:
        return answer
    paths = sequence({"type": "string", "enum": list(available_files)}, 3)
    return {"type": "object", "anyOf": [answer, closed(read={**paths, "minItems": 1})]}


def plain(value, limit=500):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or any(not char.isprintable() for char in value)
        or re.search(r"(?i)https?://|<think|<!--", value)
    ):
        raise ReviewError("Unexpected review text")
    # Quotes, lists, mentions and remote Markdown images are never model-controlled.
    value = html.escape(value.strip()).replace("@", "＠")
    return re.sub(r"([\\\[\]\x60*_~!|])", r"\\\1", value)


def finding(item, context):
    if not isinstance(item, dict) or set(item) != FIELDS:
        raise ReviewError("Incomplete finding")
    path, side, line = item["path"], item["side"], item["line"]
    if not (
        item["severity"] in SEVERITIES
        and item["origin"] in ("introduced", "exposed")
        and isinstance(path, str)
        and side in ("new", "old")
        and type(line) is int
        and line > 0
        and (side, line) in context.lines.get(path, set())
    ):
        raise ReviewError("Finding lacks a valid changed line")
    return "\n".join(
        [
            f"**{item['severity'].title()}** · {plain(path, 512)}:{line} ({side}) · {item['origin']}",
            f"- Scenario · {plain(item['scenario'])}",
            f"- Evidence · {plain(item['evidence'])}",
            f"- Impact · {plain(item['impact'])}",
            f"- Fix · {plain(item['fix'])}",
            f"- Regression check · {plain(item['test'])}",
        ]
    )


def report(result, context):
    if set(result) != {"findings", "questions", "checked", "follow_up"}:
        raise ReviewError("Invalid review fields")
    checked = plain(result["checked"])
    if sum(char.isalnum() for char in result["checked"]) < 2:
        raise ReviewError("Review lacks a meaningful coverage description")
    items, questions = result["findings"], result["questions"]
    if (
        not isinstance(items, list)
        or len(items) > 5
        or not isinstance(questions, list)
        or len(questions) > 3
    ):
        raise ReviewError("Invalid review counts")
    entries = [finding(item, context) for item in items]
    verdict = "No findings" if not questions else "Open questions"
    if entries:
        ordered = sorted(
            zip(items, entries), key=lambda pair: SEVERITIES.index(pair[0]["severity"])
        )
        entries = [entry for _, entry in ordered]
        verdict = "Changes recommended" if ordered[0][0]["severity"] == "blocker" else "Findings"
    parts = [f"### {verdict}", f"Checked · {checked}", *entries]
    if questions:
        parts.append("**Questions**\n" + "\n".join(f"- {plain(q)}" for q in questions))
    if result["follow_up"] != "":
        parts.append("**Previous findings** · " + plain(result["follow_up"]))
    return "\n\n".join(parts)
