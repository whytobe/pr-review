"""Only a signed, explicit request from an enrolled person can spend a runner slot."""

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from .transport import ReviewError

LOGIN = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}"
REPO = re.compile(rf"{LOGIN}/[A-Za-z0-9_.-]{{1,100}}")
SHA = re.compile("[0-9a-f]{40}")
LABEL = "ai-review"


def valid_name(value):
    return (
        isinstance(value, str) and REPO.fullmatch(value) and value.split("/")[1] not in (".", "..")
    )


def positive(value):
    return type(value) is int and value > 0


@dataclass(frozen=True)
class Ticket:
    repository: str
    repo_id: int
    installation: int
    number: int
    login: str
    actor_id: int
    comment: int | None
    head: str | None

    def __post_init__(self):
        if not (
            valid_name(self.repository)
            and all(
                positive(v) for v in (self.repo_id, self.installation, self.number, self.actor_id)
            )
            and re.fullmatch(LOGIN, self.login)
            and (
                (positive(self.comment) and self.head is None)
                or (
                    self.comment is None and isinstance(self.head, str) and SHA.fullmatch(self.head)
                )
            )
        ):
            raise ValueError("Invalid review request")

    @property
    def group(self):
        return f"{self.repo_id}-{self.number}"

    def fields(self):
        return asdict(self)


def allowed(ticket, path):
    # Match immutable IDs as well as the name. Renames and transfers require re-enrollment.
    policy = json.loads(Path(path).read_text(encoding="utf-8"))
    entry = policy.get(str(ticket.repo_id))
    return (
        isinstance(entry, dict)
        and entry.get("repository") == ticket.repository
        and positive(entry.get("installation"))
        and entry["installation"] == ticket.installation
        and isinstance(entry.get("requesters"), list)
        and all(positive(uid) for uid in entry["requesters"])
        and ticket.actor_id in entry["requesters"]
    )


def from_event(event, data):
    sender = data["sender"]
    if sender["type"] != "User":
        return None
    comment_id = head = None
    if event == "issue_comment" and data["action"] == "created":
        issue = data["issue"]
        comment = data["comment"]
        if (
            not issue.get("pull_request")
            or issue["state"] != "open"
            or comment["user"]["id"] != sender["id"]
            or comment["user"]["type"] != "User"
            or comment["body"].strip() != "/review"
        ):
            return None
        number, comment_id = issue["number"], comment["id"]
    elif event == "pull_request" and data["action"] == "labeled":
        pr = data["pull_request"]
        if data["label"]["name"] != LABEL or pr["state"] != "open":
            return None
        number, head = pr["number"], pr["head"]["sha"]
    else:
        return None
    repo = data["repository"]
    return Ticket(
        repo["full_name"],
        repo["id"],
        data["installation"]["id"],
        number,
        sender["login"],
        sender["id"],
        comment_id,
        head,
    )


def verify_request(github, ticket):
    """Recheck authenticated identity, current write access and live intent."""
    actor = github.get(f"/collaborators/{ticket.login}/permission")
    if actor["user"]["id"] != ticket.actor_id or actor["permission"] not in (
        "write",
        "admin",
        "maintain",
    ):
        raise ReviewError("Requester lacks write access")
    pr = github.get(f"/pulls/{ticket.number}")
    repo = pr["base"]["repo"]
    if not (
        repo["id"] == ticket.repo_id
        and repo["full_name"] == ticket.repository
        and pr["base"]["ref"] == repo["default_branch"]
        and pr["number"] == ticket.number
        and pr["state"] == "open"
        and not pr["merged"]
        and SHA.fullmatch(pr["head"]["sha"])
        and SHA.fullmatch(pr["base"]["sha"])
    ):
        raise ReviewError("Expected an open PR against the enrolled default branch")
    if ticket.comment is not None:
        current = github.get(f"/issues/comments/{ticket.comment}")
        if (
            current["id"] != ticket.comment
            or current["issue_url"] != f"{github.root}/issues/{ticket.number}"
            or current["user"]["id"] != ticket.actor_id
            or current["user"]["type"] != "User"
            or current["body"].strip() != "/review"
        ):
            raise ReviewError("Command no longer applies")
    elif ticket.head != pr["head"]["sha"] or LABEL not in {l["name"] for l in pr["labels"]}:
        raise ReviewError("Label request no longer applies")
    return pr
