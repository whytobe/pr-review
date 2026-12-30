"""Run in a trusted controller workflow. Never check out or execute the target PR."""

import hashlib
import json
import os
import sys
from pathlib import Path

from .access import Ticket, verify_request
from .context import Context
from .model import TEMPLATE, Usage, analyze
from .report import MARKER, report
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

    heading = (
        "## AI review · advisory\n\n"
        f"Head {pr['head']['sha']} · base {pr['base']['sha']}\n\n"
        "Static analysis only. No tests executed by this reviewer."
    )
    try:
        context = Context(github, pr)
        result = analyze(
            context,
            pr,
            old["body"] if old else "",
            env,
            lambda: ensure_current(github, ticket, pr),
            usage or Usage(),
        )
        summary = report(result, context)
    except (ReviewError, KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
        ensure_current(github, ticket, pr)
        publish(
            github,
            ticket.number,
            old,
            (
                f"{MARKER}\n{heading}\n\n### Review incomplete\n\n"
                "No verdict. Check the private controller run and request a fresh review."
            ),
        )
        if isinstance(exc, ReviewError):
            raise
        raise ReviewError("Incomplete review data") from exc

    ensure_current(github, ticket, pr)
    coverage = f"Files reviewed · {len(context.lines)} · " + (
        "Central and repository guidance" if context.rules else "Central guidance"
    )
    publish(github, ticket.number, old, f"{success}\n{heading}\n\n{coverage}\n\n{summary}")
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
