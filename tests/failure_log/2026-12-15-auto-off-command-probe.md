- date: 2026-12-15
- test: `tests/native_claude/test_mod.py::test_auto_validation_native_confirmations[feedback-unsupported-submit]`
- kind: test bug
- PR: #2289

Both native versions timed out waiting for the off-command probe. The fixture lacked the
bundled Smart Router skill that registers the command in launched sessions, and discarded
command exceptions. Install that skill in the disposable Claude config, save command errors,
and require Auto's `/model` guidance before checking the preserved form and manual submission.
