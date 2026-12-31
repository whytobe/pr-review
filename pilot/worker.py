"""Run in a trusted controller workflow. Never check out or execute the target PR."""

import hashlib
import json
import os
import sys
from pathlib import Path

from .access import Ticket, verify_request
from .citations import CitationError
from .context import Context
from .model import TEMPLATE, Usage, analyze
from .report import MARKER, coverage, incomplete, previous_findings, reason, report
from .transport import GitHub, ReviewError


def previous_review(github, number, slug):
    # A human can paste a marker in a comment. Only update this App's own comment.
    for page in range(1, 11):
        comments = github.get(f"/issues/{number}/comments?per_page=100&page={page}")
        for comment in comments:
            author = comment.get("user") or {}
            if (
                author.get("type") == "Bot"
                and author.get("login") == slug + "[bot]"
                and (comment.get("body") or "").startswith(MARKER + "\n")
            ):
                return comment
        if len(comments) < 100:
            return None
    raise ReviewError("Cannot establish comment ownership within the page limit")


def snapshot(pr):
    return pr["base"]["sha"], pr["head"]["sha"], pr["title"], pr["body"]


def ensure_current(github, ticket, pr):
    if snapshot(verify_request(github, ticket)) != snapshot(pr):
        raise ReviewError("PR changed during review. Request another review")


def fingerprint(pr, env):
    values = [
        snapshot(pr),
        env["GITHUB_SHA"],
        env.get("REVIEW_PROFILE")
        or [env["REVIEW_FORMAT"], env["REVIEW_MODEL"], env["REVIEW_BASE_URL"]],
        TEMPLATE.read_text(encoding="utf-8"),
    ]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def publish(github, number, old, body):
    if old:
        result = github.write("PATCH", f"/issues/comments/{old['id']}", {"body": body})
    else:
        result = github.write("POST", f"/issues/{number}/comments", {"body": body})
    if result["body"] != body or (old and result["id"] != old["id"]):
        raise ReviewError("GitHub did not confirm the review comment")


def review_comment(marker, summary, pr, coverage=None):
    # A push does not trigger a review. Keep the reviewed commit next to the decision.
    head = pr["head"]["sha"]
    heading, _, content = summary.partition("\n")
    body = f"{marker}\n{heading} · `{head[:8]}`\n{content}"
    if coverage:
        body += f"\n\n{coverage}"
    return (
        f"{body}\n\n**AI review only** · Head `{head}` · base `{pr['base']['sha']}`\n\n"
        "No tests executed by this reviewer. Check CI and approvals separately. "
        "Request `/review` again if the revision changes."
    )


def failure_diagnostic(error, stage, calls, context):
    """For private job logs only. Do not log model values, paths, PR data or raw errors."""
    details = {
        "stage": stage,
        "reason": reason(error),
        "calls": calls,
        "reviewed_patches": len(context.lines) if context else 0,
        "changed_lines": sum(map(len, context.lines.values())) if context else 0,
    }
    if isinstance(error, CitationError):
        details.update(citation=error.kind, finding=error.position)
    return "Review diagnostic " + json.dumps(details, sort_keys=True)


def run(ticket, env, usage=None):
    if str(ticket.installation) != env["APP_INSTALLATION"] or not env["APP_SLUG"]:
        raise ReviewError("App installation mismatch")
    github = GitHub(env["APP_TOKEN"], ticket.repository)
    pr = verify_request(github, ticket)
    old = previous_review(github, ticket.number, env["APP_SLUG"])
    digest = fingerprint(pr, env)
    success = f"{MARKER}\n<!-- complete:{digest} -->"
    if old and old["body"].startswith(success + "\n"):
        return "Already reviewed this revision and configuration"

    previous = previous_findings(old["body"]) if old else []
    usage = usage or Usage()
    context = None
    stage = "context"
    try:
        context = Context(github, pr)
        stage = "model"
        result = analyze(
            context,
            pr,
            "\n".join(f"{n}. {issue}" for n, issue in enumerate(previous, 1)),
            env,
            lambda: ensure_current(github, ticket, pr),
            usage,
        )
        stage = "report"
        summary = report(result, context, previous)
        body = review_comment(success, summary, pr, coverage(context, complete=True))
        # Escaping untrusted fields can expand them far beyond the model's output.
        if len(body) > 65_000:
            raise ReviewError("Review comment too large")
    except (ReviewError, KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
        if stage == "model" and usage.phase:
            stage = usage.phase
        usage.diagnostic = failure_diagnostic(exc, stage, usage.calls, context)
        ensure_current(github, ticket, pr)
        publish(
            github,
            ticket.number,
            old,
            review_comment(
                MARKER, incomplete(previous, exc), pr, coverage(context, complete=False)
            ),
        )
        if isinstance(exc, ReviewError):
            raise
        raise ReviewError("Incomplete review data") from exc

    ensure_current(github, ticket, pr)
    publish(github, ticket.number, old, body)
    return "Review published"


def main():
    path = Path(os.environ["RUNNER_TEMP"]) / "review-ticket.json"
    ticket = Ticket(**json.loads(path.read_text(encoding="utf-8")))
    path.unlink()
    usage = Usage()
    try:
        print(run(ticket, os.environ, usage))
    finally:
        print(usage.summary())


if __name__ == "__main__":
    try:
        main()
    except ReviewError as exc:
        sys.exit(str(exc))
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        sys.exit("Review worker failed")
