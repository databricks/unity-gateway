- date: 2026-12-11
- test: `tests/test_smart_router.py::test_subagent_audit_mismatch_is_silent`
- kind: change detector
- PR: #2288

The Claude case captured only `ucode.cli`, so it missed debug diagnostics after
the result-hook implementation moved out of the CLI. Capture the package logger
instead. Both agent cases still require the mismatch
diagnostic and empty terminal output; product behavior is unchanged.
