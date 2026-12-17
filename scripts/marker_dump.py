"""Dump every collected node id with its markers, for the flaky-run planner.

Loaded with `pytest -p scripts.marker_dump --collect-only` by scripts/flaky_plan.py:
the live lanes select cases with `-m <expression>`, so the planner must know each
node's markers to route a quarantined id to the lanes that run it. The dump writes
one JSON object per line, `{id: <repo-relative id>, markers: [...]}`, to the file
named by MARKER_DUMP_FILE; without that variable the plugin does nothing. It lives
in scripts/ (not tests/) because the e2e_cuj conftest refuses runs whose command
line loads a plugin from the tests package, and importing tests.quarantine at
plugin-load time would trip the same guard.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def pytest_collection_modifyitems(config, items):
    dump_file = os.environ.get("MARKER_DUMP_FILE")
    if not dump_file:
        return
    from tests.quarantine import canonical_test_id

    records = [
        {
            "id": canonical_test_id(item),
            "markers": sorted({marker.name for marker in item.iter_markers()}),
        }
        for item in items
    ]
    Path(dump_file).write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )
    print(f"marker-dump: {len(records)} collected node(s) with markers -> {dump_file}")
