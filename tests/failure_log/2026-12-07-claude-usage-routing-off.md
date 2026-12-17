- date: 2026-12-07
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[savings.test.ts]`
- kind: caught regression
- PR: #2198

The native component cases reproduced a Usage pane that stayed open with Smart
Routing text after routing was disabled. An expired estimate also stopped the
control-file polling needed to notice a later off toggle. Disabling routing now
closes the pane, its renderer suppresses routing content if closing is denied,
and an open pane keeps checking controls after its estimate expires, even with
the prompt hidden behind the full-window pane. Launches with routing off and
savings enabled retain Claude's built-in Usage command.
