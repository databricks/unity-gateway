- date: 2026-12-24
- test: `tests/test_codex_desktop_evidence.py::test_settings_failure_reports_only_fixed_changed_root_labels`
- kind: pending investigation
- PR: #2683

The native journey completed on/off/on tasks and command/log assertions, then
failed its byte-for-byte settings check. Existing artifacts identify config.toml
but cannot establish the changed keys or whether contents or formatting changed.

The same byte-equality predicate now records bounded fixed file/root-key labels
and equality flags before failing. Unknown keys map to other; values, comments,
paths and exception text are not exported. Missing, malformed and oversized files
remain failures with an unparsed diagnostic. Assertions and production behavior
remain unchanged; the actual native settings change still needs evidence.
