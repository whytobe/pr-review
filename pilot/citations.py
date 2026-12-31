"""Bind model citations to changed lines of the current snapshot only."""

from .assessment import MAX_FINDINGS
from .context import DIFF_LIMIT, changed_rows
from .transport import ReviewError


class CitationError(ReviewError):
    def __init__(self, kind, position):
        super().__init__("Finding lacks a valid changed line")
        # Only a fixed category and the controller's ordinal reach the private log.
        self.kind = kind
        self.position = position


def index_patches(context):
    """Number the reviewed changes once, retaining original paths and source rows locally."""
    remaining = DIFF_LIMIT - sum(len(item["patch"]) for item in context.patches)
    locations = []
    patches = []
    for item in context.patches:
        path = item["path"]
        rows = item["patch"].split("\n")
        first = len(locations) + 1
        for offset, side, number in changed_rows(item["patch"]):
            if (side, number) not in context.lines[path]:
                raise ReviewError("Invalid patch hunk")
            locations.append((path, side, number))
            rows[offset] = f"[{len(locations)}]{rows[offset]}"
        marked = "\n".join(rows)
        extra = len(marked) - len(item["patch"])
        if extra <= remaining:
            patches.append(dict(item, patch=marked))
            remaining -= extra
        else:
            # Never truncate a hunk or drop a complete patch to fit annotations.
            patches.append(dict(item, first_change_id=first))
    return patches, locations


def resolve(result, locations):
    """Reject the whole answer on bad IDs. Never guess a nearby line or drop a finding."""
    findings = result.get("findings")
    if not isinstance(findings, list) or len(findings) > MAX_FINDINGS:
        raise ReviewError("Invalid review fields")
    resolved = []
    for position, item in enumerate(findings, 1):
        if not isinstance(item, dict):
            raise ReviewError("Invalid review fields")
        if not {"path", "line", "side"}.isdisjoint(item):
            raise CitationError("supplied_coordinates", position)
        if "change_id" not in item:
            raise CitationError("missing_id", position)
        change_id = item["change_id"]
        if type(change_id) is not int:
            raise CitationError("invalid_id_type", position)
        if not 1 <= change_id <= len(locations):
            raise CitationError("id_out_of_range", position)
        path, side, number = locations[change_id - 1]
        finding = dict(item, path=path, side=side, line=number)
        del finding["change_id"]
        resolved.append(finding)
    return dict(result, findings=resolved)
