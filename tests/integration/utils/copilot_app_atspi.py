"""AT-SPI client for the GitHub Copilot app, run by the system Python that has the GI bindings.

usage: python3 copilot_app_atspi.py '<json request>'

The request names an ``op`` (``find``, ``extents``, ``press``, ``focus`` or ``tree``), an AT-SPI
``role`` (any role for ``extents``), a ``name`` regular expression, and optionally ``showing`` (only
elements on screen) and ``index``. ``extents`` prints each match's screen box as x, y, width, height.
It prints one JSON result; a ``press`` or ``focus`` without a match exits with status 3.
"""

import json
import re
import sys

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi  # noqa: E402

APP_NAME = "github"
STATES = {
    "showing": Atspi.StateType.SHOWING,
    "checked": Atspi.StateType.CHECKED,
    "focused": Atspi.StateType.FOCUSED,
    "enabled": Atspi.StateType.ENABLED,
}


def apps():
    desktop = Atspi.get_desktop(0)
    for index in range(desktop.get_child_count()):
        try:
            app = desktop.get_child_at_index(index)
        except Exception:  # noqa: BLE001 (an app that just exited)
            continue
        if app is not None and (app.get_name() or "") == APP_NAME:
            yield app


def walk(node, depth=0):
    yield node, depth
    try:
        count = node.get_child_count()
    except Exception:  # noqa: BLE001 (a node the page replaced while re-rendering)
        return
    for index in range(count):
        try:
            child = node.get_child_at_index(index)
        except Exception:  # noqa: BLE001
            continue
        if child is not None:
            yield from walk(child, depth + 1)


def describe(node):
    states = node.get_state_set()
    return {
        "role": node.get_role_name(),
        "name": node.get_name() or "",
        "states": sorted(name for name, state in STATES.items() if states.contains(state)),
    }


def matches(request):
    pattern = re.compile(request["name"])
    found = []
    for app in apps():
        for node, _ in walk(app):
            try:
                if request.get("role") and node.get_role_name() != request["role"]:
                    continue
                if not pattern.search(node.get_name() or ""):
                    continue
                if request.get("showing") and not node.get_state_set().contains(
                    Atspi.StateType.SHOWING
                ):
                    continue
                found.append((node, describe(node)))
            except Exception:  # noqa: BLE001
                continue
    return found


def main():
    request = json.loads(sys.argv[1])
    op = request["op"]
    if op == "tree":
        rows = []
        for app in apps():
            for node, depth in walk(app):
                try:
                    row = describe(node)
                except Exception:  # noqa: BLE001
                    continue
                if row["name"] or row["role"] in ("entry", "radio menu item", "menu item"):
                    rows.append({"depth": depth, **row})
        print(json.dumps(rows))
        return 0
    found = matches(request)
    if op == "find":
        print(json.dumps([row for _, row in found]))
        return 0
    if op == "extents":
        boxes = []
        for node, _ in found:
            box = node.get_component_iface().get_extents(Atspi.CoordType.SCREEN)
            boxes.append([box.x, box.y, box.width, box.height])
        print(json.dumps(boxes))
        return 0
    index = request.get("index", 0)
    if index >= len(found):
        print(json.dumps({"error": f"no {request['role']} matching {request['name']!r}"}))
        return 3
    node, row = found[index]
    if op == "press":
        action = node.get_action_iface()
        done = bool(action and action.do_action(0))
    elif op == "focus":
        done = bool(node.get_component_iface().grab_focus())
    else:
        raise SystemExit(f"unknown op {op}")
    print(json.dumps({"done": done, **row}))
    return 0 if done else 4


if __name__ == "__main__":
    sys.exit(main())
