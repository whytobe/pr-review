"""Turn validated evidence into one advisory GitHub comment."""

import html
import re

from .assessment import AREAS, MAX_PREVIOUS, RISK, SEVERITIES, validate
from .transport import ReviewError

MARKER = "<!-- on-demand-pr-review:v1 -->"
ESCAPES = r"([\\\[\]\x60*_~!|])"
ISSUE = re.compile(
    r"\*\*(Blocker|Important)\*\* · (.+:\d+ \((?:old|new)\)) · (?:introduced|exposed)"
)
PENDING = "- **Unverified** · "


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
    return re.sub(ESCAPES, r"\\\1", value)


def evidence(value):
    if sum(char.isalnum() for char in value) < 2:
        raise ReviewError("Review lacks meaningful evidence")
    return plain(value)


def previous_findings(body):
    """Read the App's own visible anchors, including v1 and unresolved rechecks.

    Compact each item before joining so the old 5,000-character prompt limit
    can never cut off a later finding. Re-escape any text before publication.
    """
    entries = []
    lines = body.splitlines()
    for i, line in enumerate(lines):
        if match := ISSUE.fullmatch(line):
            severity, anchor = match.groups()
            scenario = lines[i + 1] if i + 1 < len(lines) else ""
            summary = (
                scenario.removeprefix("- Scenario · ")
                if scenario.startswith("- Scenario · ")
                else ""
            )
            raw = f"{severity} · {anchor[-255:]} · {summary}"
        elif line.startswith(PENDING):
            raw = line.removeprefix(PENDING)
        else:
            continue
        entries.append(html.unescape(re.sub(r"\\" + ESCAPES, r"\1", raw))[:480])
    if len(entries) > MAX_PREVIOUS:
        raise ReviewError("Unexpected prior review size")
    return entries


def incomplete(previous):
    parts = [
        "## ⚪ INCOMPLETE · Review incomplete",
        "No verdict. Check the controller run and request a fresh review with `/review`.",
    ]
    if previous:
        parts.append("**Previous findings awaiting a fresh review**")
        parts.append("\n".join(PENDING + plain(item) for item in previous))
    return "\n\n".join(parts)


def finding(item, *, leading):
    path = plain(item["path"], 512)
    lines = [
        f"**{item['severity'].title()}** · {path}:{item['line']} ({item['side']}) · {item['origin']}",
        f"- Scenario · {evidence(item['scenario'])}",
        f"- Evidence · {evidence(item['evidence'])}",
    ]
    if not leading:
        lines.append(f"- Impact · {evidence(item['impact'])}")
    lines.append(f"- Fix · {evidence(item['fix'])}")
    lines.append(f"- Regression check · {evidence(item['test'])}")
    return "\n".join(lines)


def _count(n, noun):
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _overview(result, ordered):
    questions = result["questions"]
    blockers = sum(item["severity"] == "blocker" for item in ordered)
    counts = [
        _count(blockers, "blocker"),
        _count(len(ordered) - blockers, "warning"),
        _count(len(questions), "question"),
    ]
    pending = [item for item in result["follow_up"] if item["status"] == "unverified"]
    if pending:
        counts.append(f"{len(pending)} unverified from last review")
    if blockers:
        title = "🔴 BLOCK · Fix before merge"
    elif ordered:
        title = "🟡 CAUTION · Review warnings before merge"
    elif questions:
        title = "🟡 CAUTION · Open questions"
    elif pending:
        title = "🟡 CAUTION · Recheck previous findings"
    else:
        title = "🟢 PASS · No findings in the reviewed changes"
    if ordered:
        lead = f"**{AREAS[ordered[0]['area']]} · Impact** · {evidence(ordered[0]['impact'])}"
    elif questions:
        lead = f"**Verify · {AREAS[questions[0]['area']]}** · {evidence(questions[0]['question'])}"
    elif pending:
        lead = "Confirm whether the earlier findings were fixed."
    else:
        lead = "Continue with the normal CI and approval process."
    return [
        f"## {title}",
        lead,
        "**" + " · ".join(counts) + "**",
        (
            f"**Risk** · {RISK[result['risk_basis']]} · **Blast radius** · {result['blast_radius'].title()}"
            f"  \n**Scope** · {evidence(result['scope'])}"
        ),
    ]


def _coverage(result, ordered):
    # Only reported areas appear. Direct evidence of a defect takes precedence.
    rows = {}
    limited = (
        ordered
        or result["questions"]
        or any(note["status"] == "unverified" for note in result["follow_up"])
    )
    for item in result["checked"]:
        # One observed detail cannot clear a broad category with open issues.
        partial = limited and item["area"] in ("requirements", "correctness")
        rows[item["area"]] = ("Checked only" if partial else "🟢 Pass", evidence(item["evidence"]))
    for item in reversed(result["questions"]):
        rows[item["area"]] = ("⚪ Unverified", evidence(item["question"]))
    for item in reversed(ordered):
        status = "🔴 Fail" if item["severity"] == "blocker" else "🟡 Warning"
        rows[item["area"]] = (status, evidence(item["evidence"]))
    table = ["| Area | Result | Evidence or question |", "| --- | --- | --- |"]
    priority = [item["area"] for item in ordered + result["questions"] + result["checked"]]
    for area in dict.fromkeys(priority):
        status, detail = rows[area]
        table.append(f"| {AREAS[area]} | {status} | {detail} |")
    return (
        "<details>\n<summary>Review by area · static analysis</summary>\n\n"
        + "\n".join(table)
        + "\n\n</details>"
    )


def _rechecks(result, previous):
    lines = ["**Previous findings**"]
    for note in sorted(result["follow_up"], key=lambda row: row["id"]):
        prior = plain(previous[note["id"] - 1])
        if note["status"] == "open":
            item = result["findings"][note["finding"] - 1]
            label = f"Still open at {plain(item['path'], 512)}:{item['line']}"
        else:
            label = note["status"].title()
        lines.append(f"- **{label}** · {prior}")
        lines.append(f"  - {evidence(note['evidence'])}")
    return "\n".join(lines)


def report(result, context, previous=()):
    validate(result, context, previous)
    ordered = sorted(result["findings"], key=lambda item: SEVERITIES.index(item["severity"]))
    parts = _overview(result, ordered)
    # The overview already shows the first impact or the first question.
    parts.extend(finding(item, leading=i == 0) for i, item in enumerate(ordered))
    questions = result["questions"] if ordered else result["questions"][1:]
    if questions:
        parts.append(
            "**Questions**\n"
            + "\n".join(
                f"- {AREAS[item['area']]} · {evidence(item['question'])}" for item in questions
            )
        )
    if previous:
        parts.append(_rechecks(result, previous))
    parts.append(_coverage(result, ordered))
    return "\n\n".join(parts)
