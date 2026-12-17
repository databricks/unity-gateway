- date: 2026-12-05
- test: `tests/test_macos_cowork_harness.py::test_shared_terminal_timeout_keeps_phase_evidence`
- kind: test bug
- PR: #2157

Windows translated fixture newlines to CRLF while the offset used a character count. The fixture now writes native log bytes and computes the offset in bytes, including a multibyte character.
