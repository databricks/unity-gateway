- date: 2026-12-22
- test: `tests/test_codex_prompt.py::test_single_word_prompt_checks_installed_commands`
- kind: caught regression
- PR: #2651

The native help probe returned bytes, so parsing the command list raised TypeError
for one-word prompts. Requesting text from the subprocess also normalizes Windows
line endings before extracting commands and aliases.
