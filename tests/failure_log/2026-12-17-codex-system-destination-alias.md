- date: 2026-12-17
- test: `tests/test_codex_catalog.py::test_custom_service_gets_hidden_system_destination_aliases`
- kind: caught regression
- PR: #0

Both the GPT and non-GPT cases failed against the previous implementation because a custom service's explicit system destination had no catalog alias. Copy the selected entry's metadata to hidden aliases for a single explicit system destination and its native Codex GPT ID, without replacing requested entries. Multiple and non-system destinations do not establish aliases. PR number is unassigned; no PR was opened for this local change.
