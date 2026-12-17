- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_control_reports_unchanged_when_user_writes_are_disabled`
- kind: caught regression
- PR: #2231

The routing control printed enabled or disabled even when dry-run or machine-wide
scope suppressed user writes. It now reports that routing is unchanged before
attempting either mutation. Cases cover both initial preferences, both actions,
and both suppressed-write scopes, requiring identical hook and preference files.

Historical: the named initial-state matrix no longer exists; current dry-run coverage is narrower.
