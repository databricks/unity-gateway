- date: 2026-12-15
- test: `tests/test_codex_hook_approval.py::test_prompt_defaults_no_and_approves_only_reviewed_native_identity`
- kind: test bug
- PR: #2231

Windows native metadata uses command_windows, but the fixture reported the POSIX command, so UG correctly rejected it before prompting. Model the platform-selected handler and retain exact prompt, native key/hash write and default/decline assertions. Platform selection has an independent focused check.

Historical: approval is now noninteractive; `test_noninteractive_on_approves_only_native_identity` checks the native identity instead of the former prompt.
