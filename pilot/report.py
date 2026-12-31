"""Turn validated evidence into one advisory GitHub comment."""

import html
import re

from .assessment import AREAS, MAX_PREVIOUS, RISK, SEVERITIES, validate
from .transport import RequestError, ReviewError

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


# These are controller-authored messages. Never interpolate an arbitrary
# exception, provider response, PR payload or configuration into a comment.
PUBLIC_REASONS = {
    "Expected between 1 and 100 changed files",
    "Incomplete PR file list",
    "Duplicate changed file",
    "No complete text patches",
    "Truncated patch hunk",
    "Malformed patch",
    "Invalid patch hunk",
    "Partial patch requires manual review",
    "Path requires manual review",
    "Non-text context requires manual review",
    "Context exceeds the review limit",
    "Incomplete or binary context",
    "Missing declared context",
    "Too many declared context files",
    "No complete context window fits the byte budget",
    "Invalid context request",
    "No context rounds remain",
    "Model reached the output token limit",
    "Flash output budget unknown or exhausted",
    "Invalid model response",
    "Model response incomplete",
    "Invalid review fields",
    "Finding lacks a valid changed line",
    "Ambiguous model response",
    "Invalid review area fields",
    "No findings, questions or verified areas",
    "Duplicate checked area",
    "Missing or unexpected previous finding",
    "Invalid follow-up reference",
    "Review comment too large",
    "Unexpected review text",
    "Review lacks meaningful evidence",
    "Upstream response exceeds the size limit",
    "Upstream unavailable or invalid JSON",
    "Go rolling allowance unavailable",
    "Go weekly allowance unavailable",
    "Go monthly allowance unavailable",
    "Go allowance or privacy metadata missing",
    "Go could not confirm the no-training policy",
    "Go could not confirm zero data retention for DeepSeek",
}


def reason(error):
    if isinstance(error, RequestError) and type(error.status) is int and 400 <= error.status <= 599:
        return f"Upstream HTTP {error.status}"
    if isinstance(error, ReviewError) and str(error) in PUBLIC_REASONS:
        return str(error)
    return "The controller could not validate the review data or configuration"


def incomplete(previous, error=None):
    parts = [
        "## ⚪ INCOMPLETE · Review incomplete",
        f"**Reason** · {reason(error)}.",
        "No verdict. Review manually or request `/review` after resolving the cause.",
    ]
    if previous:
        parts.append("**Previous findings awaiting a fresh review**")
        parts.append("\n".join(PENDING + plain(item) for item in previous))
    return "\n\n".join(parts)


def coverage(context, *, complete):
    if context is None:
        return ""
    parts = []
    reviewed, omitted = len(context.lines), context.omitted
    if complete:
        guidance = "Central and repository guidance" if context.rules else "Central guidance"
        parts.append(f"Files reviewed · {reviewed} of {reviewed + len(omitted)} · {guidance}")
    if omitted:
        parts.append("**Not reviewed · manual inspection required**")
        parts.extend(f"- {display_path(path)} · {why}" for path, why in omitted.items())
    if complete and context.excerpts:
        parts.append(
            "Additional context from excerpts only · "
            + ", ".join(display_path(path) for path in context.excerpts)
        )
    text = "\n".join(parts)
    if len(text) > 30_000:
        # Keep exceptionally long names from displacing prior findings or
        # creating a half-rendered Markdown list.
        text = text[:30_000].rsplit("\n", 1)[0] + "\n- List shortened. Check all changed files."
    return text


def display_path(path):
    # A valid Git filename may contain Markdown, mentions or comment syntax.
    escaped = html.escape(path).replace("@", "＠")
    return re.sub(ESCAPES, r"\\\1", escaped)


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


def _overview(result, ordered, partial):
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
    elif partial:
        title = "🟡 CAUTION · Partial review"
    else:
        title = "🟢 PASS · No findings in the reviewed changes"
    if ordered:
        lead = f"**{AREAS[ordered[0]['area']]} · Impact** · {evidence(ordered[0]['impact'])}"
    elif questions:
        lead = f"**Verify · {AREAS[questions[0]['area']]}** · {evidence(questions[0]['question'])}"
    elif pending:
        lead = "Confirm whether the earlier findings were fixed."
    elif partial:
        lead = "Review the omitted files manually before merging."
    else:
        lead = "Continue with the normal CI and approval process."
    if partial:
        counts.append(_count(partial, "file") + " not reviewed")
    return [
        f"## {title}",
        lead,
        "**" + " · ".join(counts) + "**",
        (
            f"**Risk** · {RISK[result['risk_basis']]} · **Blast radius** · {result['blast_radius'].title()}"
            f"  \n**Scope** · {evidence(result['scope'])}"
        ),
    ]


def _coverage(result, ordered, incomplete_diff):
    # Only reported areas appear. Direct evidence of a defect takes precedence.
    rows = {}
    limited = (
        ordered
        or result["questions"]
        or any(note["status"] == "unverified" for note in result["follow_up"])
    )
    for item in result["checked"]:
        # One observed detail cannot clear a broad category with open issues.
        partial = incomplete_diff or (limited and item["area"] in ("requirements", "correctness"))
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
    partial = len(getattr(context, "omitted", {}))
    if partial and previous:
        # An omitted change might be the old defect or the claimed fix.
        notes = [
            dict(note, status="unverified", evidence="Confirm the fix against the omitted files.")
            if note["status"] == "resolved"
            else note
            for note in result["follow_up"]
        ]
        result = dict(result, follow_up=notes)
        validate(result, context, previous)
    ordered = sorted(result["findings"], key=lambda item: SEVERITIES.index(item["severity"]))
    parts = _overview(result, ordered, partial)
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
    parts.append(_coverage(result, ordered, partial))
    return "\n\n".join(parts)
