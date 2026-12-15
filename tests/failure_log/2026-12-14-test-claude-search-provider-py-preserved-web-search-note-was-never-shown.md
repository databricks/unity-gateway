- date: 2026-12-14
- test: `tests/test_claude_search_provider.py::test_preserved_web_search_is_a_warning_locally_and_hidden_in_a_sandbox`
- kind: change detector
- PR: #2346

The test's name and docstring said a quiet-startup (Sandbox) launch shows the preserved-web_search
notice as a note, but `print_note` returns early under quiet startup, so the message was dropped
entirely. The product code claimed the same in its comment. The registration now uses
`if not is_quiet_startup(): print_warning(...)` — behavior is unchanged (nothing printed in a
Sandbox, a warning locally) — and the test was renamed to say the message is hidden, with its
assertions untouched.
