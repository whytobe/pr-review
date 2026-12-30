"""Claim one opaque dispatch. GitHub Actions only receives validated action inputs."""

import json
import os
import re
import sys
from pathlib import Path

from .access import Ticket, allowed
from .transport import ReviewError, endpoint, send


def claim(env):
    job = env["PILOT_JOB"]
    if not re.fullmatch("[0-9a-f]{48}", job) or not env["CLAIM_SECRET"]:
        raise ReviewError("Invalid dispatch")
    data = send(
        "POST",
        endpoint(env["PILOT_RELAY_URL"]) + "/claim",
        {
            "Authorization": "Bearer " + env["CLAIM_SECRET"],
            "User-Agent": "whytobe-pr-review/1.0 (GitHub Actions controller)",
        },
        {"job": job},
        limit=2048,
    )
    ticket = Ticket(**data)
    if env["PILOT_GROUP"] != ticket.group:
        raise ReviewError("Wrong concurrency group")
    if not allowed(ticket, env["REVIEW_ACCESS_FILE"]):
        raise ReviewError("Request outside controller enrollment")
    owner, name = ticket.repository.split("/")
    path = Path(env["RUNNER_TEMP"]) / "review-ticket.json"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        json.dump(ticket.fields(), out)
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"owner={owner}\nrepo={name}\n")


if __name__ == "__main__":
    try:
        claim(os.environ)
    except ReviewError as exc:
        sys.exit(str(exc))
    except (KeyError, TypeError, ValueError, OSError):
        sys.exit("Review claim failed")
