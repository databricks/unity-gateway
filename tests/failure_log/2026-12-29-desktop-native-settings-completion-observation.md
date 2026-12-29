- date: 2026-12-29
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_session_commands`
- kind: pending investigation
- PR: #2683

Native run 52440480553 failed strict settings preservation. Safe timeline snapshots
first differed after status in marketplaces and plugins. Existing adapter records
showed startup config and plugin calls before thread registration, but did not
establish when native mutating requests completed. The actual writer remains
unproven.

Add bounded observation of five public mutating RPCs and matching native replies.
Only fixed method labels, entry/return stage, outstanding count, tracking
completeness, and response success are recorded. Request IDs remain private;
invalid IDs, collisions, or capacity exhaustion make completeness permanently
false. Existing private-file, record, byte, and retention limits apply. Controlled
pipe tests verify overlapping requests and failures forward unchanged. No config
preservation assertion, guard, protocol decision, or native permission changes.
Parent harness will use completion evidence before its strict settings baseline;
this observation alone does not establish the writer or a native fix.
