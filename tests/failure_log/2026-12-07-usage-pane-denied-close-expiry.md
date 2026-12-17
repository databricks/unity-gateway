- date: 2026-12-07
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[savings.test.ts]`
- kind: caught regression
- PR: #2198

When closing the Usage pane was denied while opening native Usage, UG marked the
pane closed anyway. After prices expired, it stopped checking file-based routing
controls and left routing content visible after OFF. Native component cases on
Claude 2.1.337 reproduced this through the U button and command fallback. Keep the
pane open flag until closing succeeds, including downstream close-hook denials.
