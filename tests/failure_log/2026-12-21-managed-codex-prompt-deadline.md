- date: 2026-12-21
- test: `tests/test_codex_owner_contract.py::test_managed_codex_prompt_deadline_includes_hook_setup`
- kind: caught regression
- PR: #2611

A simulated ten-second CLI probe extended the managed prompt hook's routing deadline by ten seconds. The hook now measures its budget from entry.
