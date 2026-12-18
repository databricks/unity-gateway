- date: 2026-12-18
- test: `tests/test_claude_header_mod.py::test_mod_files_are_on_the_sudo_allowlist`
- kind: caught regression
- PR: #2470

The recipe install added request_gate.ts without adding its privileged path; the Python and Unix shell allowlists now include it.
