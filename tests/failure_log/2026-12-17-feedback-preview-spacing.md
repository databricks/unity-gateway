- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[feedback-target.test.ts]`
- kind: caught regression
- PR: #2484

The retained-preview case joined words separated by a zero-width space. Normalize format characters with whitespace before bounding the preview. The existing semantic-renderer case now covers that input without depending on terminal width.
