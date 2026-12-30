- date: 2026-12-22
- test: `tests/test_codex_prompt.py::test_single_word_prompt_checks_installed_commands`
- kind: test bug
- PR: #2651

The unit fixture disabled executable lookup, so Windows could not find the
temporary codex.cmd. Restore command resolution for this test and restrict PATH
to the temporary directory so an installed Codex cannot mask the failure.
