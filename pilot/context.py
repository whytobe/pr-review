"""Gather a bounded, revision-specific review without checking out a pull request."""

import base64
import hashlib
import re

from .access import SHA
from .transport import ReviewError

RULES = ".github/ai-review.md"
DIFF_LIMIT = 96_000
MAX_CONTEXT = 48_000
MAX_READS = 3
HEAD_TEXT_LIMIT = MAX_CONTEXT // MAX_READS
# Extraction is local to the controller. Never send the source blob wholesale
# merely because GitHub fits it into a single response.
MAX_SOURCE_BYTES = 1_000_000
NEARBY_LINES = 24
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


def changed_rows(patch):
    """Yield patch offsets and original Git coordinates in diff order."""
    old = new = None
    remaining_old = remaining_new = 0
    for offset, line in enumerate(patch.split("\n")):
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
                yield offset, "new", new
            elif line.startswith("-"):
                yield offset, "old", old
            if line[0] != "+":
                old += 1
                remaining_old -= 1
            if line[0] != "-":
                new += 1
                remaining_new -= 1
            if min(remaining_old, remaining_new) < 0:
                raise ReviewError("Invalid patch hunk")
    if remaining_old or remaining_new:
        raise ReviewError("Partial patch requires manual review")


def anchors(file):
    """Validate every file, even when it will not fit in the model input."""
    lines = set()
    additions = deletions = 0
    for _, side, number in changed_rows(file["patch"]):
        if number < 1 or (side, number) in lines:
            raise ReviewError("Invalid patch hunk")
        lines.add((side, number))
        additions += side == "new"
        deletions += side == "old"
    if (additions, deletions) != (file["additions"], file["deletions"]):
        raise ReviewError("Partial patch requires manual review")
    return lines


def excerpt(text, patch, budget):
    """Expand around the new-side hunk boundaries, never cut a source line or UTF-8 byte."""
    lines = text.split("\n")
    points = set()
    for line in patch.split("\n"):
        if hunk := HUNK.match(line):
            start = max(0, int(hunk[3]) - 1)
            stop = start + max(1, int(hunk[4] or 1)) - 1
            points.update((start, stop))
    points = sorted(point for point in points if point < len(lines))
    # A huge hunk is already in the patch. Its surrounding definitions and
    # callers are more useful than a second copy of the same changed lines.
    radius = NEARBY_LINES
    while points:
        ranges = []
        for point in points:
            left, right = max(0, point - radius), min(len(lines), point + radius + 1)
            if ranges and left <= ranges[-1][1]:
                left = ranges.pop()[0]
            ranges.append((left, right))
        parts = []
        used = 0
        for left, right in ranges:
            part = f"@@ lines {left + 1}-{right} @@\n" + "\n".join(lines[left:right]) + "\n"
            used += len(part.encode("utf-8"))
            if used > budget:
                break
            parts.append(part)
        else:
            return "".join(parts)
        if not radius:
            break
        radius //= 2
    raise ReviewError("No complete context window fits the byte budget")


def has_full_head(file):
    """Avoid a second model turn for a file already supplied in full."""
    if file["status"] == "added":
        return True
    lines = file["patch"].split("\n")
    first = HUNK.match(lines[0])
    if not first or first[3] != "1" or any(HUNK.match(line) for line in lines[1:]):
        return False
    # A hunk starting at line one might still have an unseen suffix. Only
    # suppress the read if the reconstructed bytes match GitHub's blob ID.
    data = "\n".join(line[1:] for line in lines if line.startswith(("+", " "))).encode()
    if not file["patch"].rstrip("\n").endswith(r"\ No newline at end of file"):
        data += b"\n"
    header = f"blob {len(data)}\0".encode()
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest() == file["sha"]


class Context:
    def __init__(self, github, pr):
        self.github = github
        self.base = pr["base"]["sha"]
        self.head = pr["head"]["sha"]
        self.base_files = BaseFiles(github, self.base)
        self.rules, self.declared = instructions(self.base_files)
        self.lines = {}
        self.blobs = {}
        self.omitted = {}
        self.excerpts = []
        self.patches = self._patches(pr)

    def _patches(self, pr):
        if not 1 <= pr["changed_files"] <= 100:
            raise ReviewError("Expected between 1 and 100 changed files")
        files = self.github.get(f"/pulls/{pr['number']}/files?per_page=100")
        if len(files) != pr["changed_files"] or any(
            sum(f[metric] for f in files) != pr[metric] for metric in ("additions", "deletions")
        ):
            raise ReviewError("Incomplete PR file list")
        candidates = {}
        changed = set()
        seen = set()
        for file in files:
            path = safe_path(file["filename"])
            if path in seen:
                raise ReviewError("Duplicate changed file")
            seen.add(path)
            changed.add(path)
            if file.get("previous_filename"):
                changed.add(safe_path(file["previous_filename"]))
            if file.get("patch") in (None, ""):
                self.omitted[path] = "No text patch from GitHub"
                continue
            # Validate even a patch that may not fit. Malformed input must not
            # silently turn into an ordinary partial review.
            if not isinstance(file["patch"], str) or not (lines := anchors(file)):
                raise ReviewError("Malformed patch")
            candidates[path] = (file, lines)

        # Maximize the number of complete patches. Retain original order in
        # the prompt and make every exclusion visible in the review.
        remaining = DIFF_LIMIT
        for path in sorted(candidates, key=lambda p: len(candidates[p][0]["patch"])):
            size = len(candidates[path][0]["patch"])
            if size > remaining:
                self.omitted[path] = f"Would exceed the {DIFF_LIMIT:,}-character diff budget"
            else:
                remaining -= size
        self.declared = [path for path in self.declared if path not in changed and path != RULES]
        patches = []
        for path, (file, lines) in candidates.items():
            if path in self.omitted:
                continue
            self.lines[path] = lines
            if (
                file["status"] != "removed"
                and SHA.fullmatch(file["sha"])
                and not has_full_head(file)
            ):
                self.blobs[path] = file["sha"]
            patches.append({"path": path, "status": file["status"], "patch": file["patch"]})
        return patches

    def read(self, paths):
        """One optional round of reads, strictly limited to advertised files."""
        if (
            not isinstance(paths, list)
            or not 1 <= len(paths) <= MAX_READS
            or not all(isinstance(p, str) for p in paths)
            or len(set(paths)) != len(paths)
            or not set(paths) <= (set(self.blobs) | set(self.declared)) - {RULES}
        ):
            raise ReviewError("Invalid context request")
        patches = {item["path"]: item["patch"] for item in self.patches}
        output = {}
        budget = MAX_CONTEXT
        # Base rules lack trustworthy new-line anchors. Reserve their full
        # cost first, then divide the balance between the requested changes.
        for path in sorted(paths, key=lambda p: p in self.blobs):
            if path in self.declared:
                item = {"revision": "base", "text": self.base_files.read(path, budget)}
            else:
                source = decode(self.github.get("/git/blobs/" + self.blobs[path]), MAX_SOURCE_BYTES)
                share = min(HEAD_TEXT_LIMIT, budget // (len(paths) - len(output)))
                item = {"revision": "head", "text": source}
                if len(source.encode("utf-8")) > share:
                    item["text"] = excerpt(source, patches[path], share)
                    item["excerpt"] = True
                    self.excerpts.append(path)
            output[path] = item
            budget -= len(item["text"].encode("utf-8"))
        return output
