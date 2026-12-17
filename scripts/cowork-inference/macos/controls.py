import json
import re

NEW_TASK_PAGE = "New task - Claude"
CLAUDE_UNAVAILABLE = re.compile(
    r"Claude (?P<kind>window|process) is unavailable(?: \(AX error (?P<ax_status>-?\d{1,11})\))?"
)


def claude_unavailable_details(error: str) -> tuple[str, int] | None:
    match = CLAUDE_UNAVAILABLE.fullmatch(error)
    if match is None:
        return None
    return match.group("kind"), int(match.group("ax_status") or 0)


def matches_labels(snapshot, labels, *, require_all=False, enabled=False, role=None):
    if isinstance(labels, str):
        labels = [labels]
    rows = json.loads(snapshot)
    fields = {
        field
        for row in rows
        if len(row) == 7 and (role is None or row[0] == role) and (not enabled or row[-2] == "1")
        for field in row[1:5]
    }
    found = [label in fields for label in labels]
    return bool(found) and (all(found) if require_all else any(found))


def first_label_with_prefix(snapshot, prefix):
    for row in json.loads(snapshot):
        if len(row) == 7 and row[-2] == "1":
            for field in row[1:5]:
                if field.startswith(prefix):
                    return field
    return None


MODEL_OPTION_ROLES = ("AXRadioButton", "AXMenuItem", "AXMenuItemRadio", "AXButton", "AXCell")


def model_option_label(snapshot, label):
    """Return the enabled picker option for label; options read "<label> <description>"."""
    for row in json.loads(snapshot):
        if len(row) == 7 and row[-2] == "1" and row[0] in MODEL_OPTION_ROLES:
            for field in row[1:5]:
                if field == label or field.startswith(f"{label} "):
                    return field
    return None
