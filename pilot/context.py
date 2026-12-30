"""Gather a bounded, revision-specific review without checking out a pull request."""

import base64
import re

from .access import SHA
from .transport import ReviewError

RULES = ".github/ai-review.md"
DIFF_LIMIT = 96_000
MAX_CONTEXT = 48_000
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
SENSITIVE = re.compile(
    r"(?i)(^|/)(\.env(?:[./]|$)|\.ssh/|\.aws/|\.npmrc$|\.netrc$|credentials\.json$|"
    r"id_(rsa|ed25519)$)|\.(key|p12|pfx|pem)$"
)


def safe_path(path):
    if (
        not isinstance(path, str)
        or not path
        or len(path) > 512
        or path.startswith("/")
        or "\\" in path
        or any(p in ("", ".", "..") for p in path.split("/"))
        or any(not c.isprintable() for c in path)
        or SENSITIVE.search(path)
    ):
        raise ReviewError("Path requires manual review")
    return path


def decode(blob, limit):
    if blob.get("encoding") != "base64" or blob.get("size", limit + 1) > limit:
        raise ReviewError("Context exceeds the review limit")
    try:
        raw = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
        text = raw.decode("utf-8")
    except (UnicodeError, ValueError) as exc:
        raise ReviewError("Non-text context requires manual review") from exc
    if len(raw) != blob["size"] or "\x00" in text:
        raise ReviewError("Incomplete or binary context")
    return text


class BaseFiles:
    """Read literal paths. The Contents API can follow symlinks to a different file."""

    def __init__(self, github, revision):
        self.github = github
        self.root = github.get(f"/git/commits/{revision}")["tree"]["sha"]
        self.trees = {}

    def read(self, path, limit, *, optional=False):
        tree = self.root
        parts = safe_path(path).split("/")
        if len(parts) > 8:
            raise ReviewError("Context path exceeds the depth limit")
        for index, name in enumerate(parts):
            if not SHA.fullmatch(tree):
                raise ReviewError("Invalid base tree")
            if tree not in self.trees:
                data = self.github.get("/git/trees/" + tree)
                if data["truncated"] or data["sha"] != tree:
                    raise ReviewError("Incomplete base tree")
                self.trees[tree] = {entry["path"]: entry for entry in data["tree"]}
            entry = self.trees[tree].get(name)
            if not entry:
                if optional:
                    return ""
                raise ReviewError("Missing declared context")
            tree = entry["sha"]
            if index == len(parts) - 1:
                if entry["mode"] not in ("100644", "100755") or not SHA.fullmatch(tree):
                    raise ReviewError("Expected a regular context file")
                return decode(self.github.get("/git/blobs/" + tree), limit)
            if entry["mode"] != "040000":
                raise ReviewError("Expected a context directory")


def instructions(base_files):
    rules = base_files.read(RULES, 12_000, optional=True)
    paths = [
        safe_path(line.removeprefix("@context ").strip())
        for line in rules.splitlines()
        if line.startswith("@context ")
    ]
    if len(paths) > 10:
        raise ReviewError("Too many declared context files")
    return rules, paths


def anchors(file):
    """Only accept citations to changed lines. Validate counts to catch cut-off patches."""
    lines = set()
    additions = deletions = 0
    old = new = None
    remaining_old = remaining_new = 0
    for line in file["patch"].split("\n"):
        hunk = HUNK.match(line)
        if hunk:
            if remaining_old or remaining_new:
                raise ReviewError("Truncated patch hunk")
            old, new = int(hunk[1]), int(hunk[3])
            remaining_old = int(hunk[2] or 1)
            remaining_new = int(hunk[4] or 1)
        elif line == r"\ No newline at end of file" or not line:
            continue
        elif old is None or line[0] not in "+- ":
            raise ReviewError("Malformed patch")
        else:
            if line.startswith("+"):
                additions += 1
                lines.add(("new", new))
            if line.startswith("-"):
                deletions += 1
                lines.add(("old", old))
            if line[0] != "+":
                old += 1
                remaining_old -= 1
            if line[0] != "-":
                new += 1
                remaining_new -= 1
            if min(remaining_old, remaining_new) < 0:
                raise ReviewError("Invalid patch hunk")
    if (
        remaining_old
        or remaining_new
        or (additions, deletions) != (file["additions"], file["deletions"])
    ):
        raise ReviewError("Partial patch requires manual review")
    return lines


class Context:
    def __init__(self, github, pr):
        self.github = github
        self.base = pr["base"]["sha"]
        self.head = pr["head"]["sha"]
        self.base_files = BaseFiles(github, self.base)
        self.rules, self.declared = instructions(self.base_files)
        self.lines = {}
        self.blobs = {}
        self.patches = self._patches(pr)

    def _patches(self, pr):
        if not 1 <= pr["changed_files"] <= 100:
            raise ReviewError("Expected between 1 and 100 changed files")
        files = self.github.get(f"/pulls/{pr['number']}/files?per_page=100")
        if len(files) != pr["changed_files"] or any(
            sum(f[metric] for f in files) != pr[metric] for metric in ("additions", "deletions")
        ):
            raise ReviewError("Incomplete PR file list")
        patches = []
        size = 0
        for file in files:
            path = safe_path(file["filename"])
            if path in self.lines or not file.get("patch"):
                raise ReviewError("Missing text patch or duplicate file")
            size += len(file["patch"])
            if size > DIFF_LIMIT:
                raise ReviewError("Diff exceeds the pilot limit")
            self.lines[path] = anchors(file)
            if file.get("previous_filename"):
                safe_path(file["previous_filename"])
            if file["status"] != "removed" and SHA.fullmatch(file["sha"]):
                self.blobs[path] = file["sha"]
            patches.append({"path": path, "status": file["status"], "patch": file["patch"]})
        return patches

    def read(self, paths):
        """One optional round of reads, strictly limited to advertised files."""
        if not isinstance(paths, list) or not 1 <= len(paths) <= 3:
            raise ReviewError("Invalid context request")
        output = {}
        budget = MAX_CONTEXT
        for path in paths:
            if not isinstance(path, str) or path in output:
                raise ReviewError("Invalid context path")
            if path in self.blobs and path != RULES:
                text = decode(self.github.get("/git/blobs/" + self.blobs[path]), budget)
                source = "head"
            elif path in self.declared:
                text = self.base_files.read(path, budget)
                source = "base"
            else:
                raise ReviewError("File outside approved review context")
            output[path] = {"revision": source, "text": text}
            budget -= len(text.encode("utf-8"))
        return output
