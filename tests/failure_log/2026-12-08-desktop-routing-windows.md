- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py`
- kind: test bug
- PR: #2231

Windows does not report POSIX permission bits the same way as Unix, so two hook tests failed by expecting a literal `0o640` after `chmod` even though the contract is to preserve the mode actually present before the operation. They now compare against that captured mode. The native catalog test also interpolated a Windows path into a TOML string without escaping it; it now serializes the value with `tomlkit`, matching the existing config helper. No product behavior changed.

Historical fixture repairs only; the former mode-preservation cases are not current native Windows evidence.
