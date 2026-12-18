- date: 2026-12-04
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: caught regression
- PR: #1982

Native component regressions exposed unsent questions carried into a different
session, malformed saved execution fields accepted on restore, and duplicate
result deliveries or resets from concurrent button presses. Clear drafts at the
session boundary, validate both execution fields, and reject busy or stale actions.
The six failing cases pass with these changes; the original failures are retained
with the validation evidence.
