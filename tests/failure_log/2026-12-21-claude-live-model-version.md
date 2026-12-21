- date: 2026-12-21
- test: `tests/integration/test_ug_claude_headless.py::test_ug_claude_headless_prompt_argument`
- kind: test bug
- PR: #2626

The model rejected Claude Code 2.1.290 with HTTP 400 before the first turn
because it requires 2.1.323 or newer. The live integration suite now uses
2.1.325, which the native mod suite already exercises. The native suite
continues to cover 2.1.290 without live inference.
