- date: 2026-12-22
- test: `tests/test_codex_prompt.py::test_native_prompt`
- kind: caught regression
- PR: #2651

Codex treats an attached image value as one file. The parser consumed the
initial prompt as another file and skipped routing. Only the split image
option consumes a list of paths.
