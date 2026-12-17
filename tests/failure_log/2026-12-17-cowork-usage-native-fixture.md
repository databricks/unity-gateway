- date: 2026-12-17
- test: `tests/native_claude/test_cowork_display.py::test_native_cowork_stream_display`
- kind: test bug
- PR: #2476

The usage test's native turn fixture omitted the required `answer` and `toolUses`
fields, so the host rejected the fixture before exercising usage accounting. The
fixture now returns a valid native response while preserving the usage assertions.
