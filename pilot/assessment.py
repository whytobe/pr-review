"""The shared model contract. Only the controller decides the overall and per-area results."""

from .context import MAX_READS
from .transport import ReviewError

SEVERITIES = ("blocker", "important")
AREAS = {
    "requirements": "Requirements",
    "correctness": "Correctness",
    "security": "Security & privacy",
    "data": "Data integrity",
    "reliability": "Reliability",
    "performance": "Performance & cost",
    "compatibility": "Compatibility",
    "maintainability": "Maintainability",
    "testing": "Tests",
    "release": "Release & operations",
    "ux": "UX & accessibility",
}
MAX_PREVIOUS = 10
MAX_FINDINGS = 5
RISK = {
    "money": "High (money)",
    "access": "High (access control)",
    "data_loss": "High (data loss or corruption)",
    "critical_flow": "High (critical flow)",
    "recoverable": "Medium (recoverable disruption)",
    "minor": "Low (minor change)",
}


def closed(**fields):
    return {
        "type": "object",
        "properties": fields,
        "additionalProperties": False,
        "required": list(fields),
    }


def sequence(item, count):
    return {"type": "array", "items": item, "maxItems": count}


def choice(values):
    return {"type": "string", "enum": list(values)}


AREA = choice(AREAS)
LEVEL = choice(("low", "medium", "high"))
TEXT = {"type": "string", "minLength": 1, "maxLength": 500}
FINDING_FIELDS = {
    "severity": choice(SEVERITIES),
    "area": AREA,
    "origin": choice(("introduced", "exposed")),
    "scenario": TEXT,
    "evidence": TEXT,
    "impact": TEXT,
    "fix": TEXT,
    "test": TEXT,
}


def review_schema(previous_count, change_count=None):
    if not 0 <= previous_count <= MAX_PREVIOUS:
        raise ReviewError("Invalid previous finding count")
    if change_count is None:
        # Revalidate resolved locations independently before rendering.
        checked = sequence(closed(area=AREA, evidence=TEXT), len(AREAS))
        finding = closed(
            **FINDING_FIELDS,
            path={"type": "string", "minLength": 1, "maxLength": 512},
            side=choice(("new", "old")),
            line={"type": "integer", "minimum": 1},
        )
    else:
        if change_count < 1:
            raise ReviewError("No complete text patches")
        # The Flash wire format has one slot per area. Null means no positive evidence.
        checked = closed(**{area: {"anyOf": [TEXT, {"type": "null"}]} for area in AREAS})
        finding = closed(
            **FINDING_FIELDS,
            change_id={"type": "integer", "minimum": 1, "maximum": change_count},
        )
    prior = closed(
        id={"type": "integer", "minimum": 1, "maximum": max(1, previous_count)},
        status=choice(("resolved", "open", "unverified")),
        finding={"type": "integer", "minimum": 0, "maximum": MAX_FINDINGS},
        evidence=TEXT,
    )
    return closed(
        findings=sequence(finding, MAX_FINDINGS),
        questions=sequence(closed(area=AREA, question=TEXT), 3),
        checked=checked,
        risk_basis=choice(RISK),
        blast_radius=LEVEL,
        scope=TEXT,
        follow_up={**sequence(prior, previous_count), "minItems": previous_count},
    )


def flash_coverage(result):
    """Require all named slots. Leave the common evidence and verdict checks in force."""
    slots = result.get("checked")
    if not isinstance(slots, dict) or slots.keys() != AREAS.keys():
        raise ReviewError("Invalid review area fields")
    rows = [{"area": area, "evidence": slots[area]} for area in AREAS if slots[area] is not None]
    return dict(result, checked=rows)


def selection_schema(count):
    ids = sequence({"type": "integer", "minimum": 1, "maximum": count}, min(count, MAX_READS))
    # Some Go backends reject uniqueItems. Enforce uniqueness in selection_paths.
    return closed(read=ids)


def selection_paths(result, available):
    """Keep the trusted path mapping local, even if the provider ignores the schema."""
    if not _matches(result, selection_schema(len(available))):
        raise ReviewError("Invalid context request")
    ids = result["read"]
    if len(ids) != len(set(ids)):
        raise ReviewError("Invalid context request")
    return [available[i - 1] for i in ids]


def _matches(value, field):
    """Check the fixed answer shape even on providers without structured output."""
    match field["type"]:
        case "object":
            fields = field["properties"]
            return (
                isinstance(value, dict)
                and value.keys() == fields.keys()
                and all(_matches(value[k], spec) for k, spec in fields.items())
            )
        case "array":
            return (
                isinstance(value, list)
                and field.get("minItems", 0) <= len(value) <= field["maxItems"]
                and all(_matches(item, field["items"]) for item in value)
            )
        case "integer":
            return type(value) is int and field["minimum"] <= value <= field.get("maximum", value)
        case "string":
            if not isinstance(value, str):
                return False
            if "enum" in field:
                return value in field["enum"]
            return field["minLength"] <= len(value) <= field["maxLength"]
    return False


def validate(result, context, previous):
    if not _matches(result, review_schema(len(previous))):
        raise ReviewError("Invalid review fields")
    findings = result["findings"]
    areas = [row["area"] for row in result["checked"]]
    if not (areas or findings or result["questions"]):
        raise ReviewError("No findings, questions or verified areas")
    if len(areas) != len(set(areas)):
        raise ReviewError("Duplicate checked area")
    for item in findings:
        if (item["side"], item["line"]) not in context.lines.get(item["path"], set()):
            raise ReviewError("Finding lacks a valid changed line")
    notes = result["follow_up"]
    if sorted(row["id"] for row in notes) != list(range(1, len(previous) + 1)):
        raise ReviewError("Missing or unexpected previous finding")
    for row in notes:
        index = row["finding"]
        if (row["status"] == "open") != bool(index) or index > len(findings):
            raise ReviewError("Invalid follow-up reference")
    if len(findings) + sum(r["status"] == "unverified" for r in notes) > MAX_PREVIOUS:
        raise ReviewError("Too many unresolved findings for a reliable recheck")
