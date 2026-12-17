- date: 2026-12-14
- test: `tests/test_codex_desktop_windows_hook.py`
- kind: pending investigation
- PR: #2231

Review identified a Windows execution coverage gap: prior component tests decoded
the POSIX command and called Click directly. They did not execute the generated
Windows command or an actual Python path containing spaces.

The new Windows-only component module creates a real venv without downloading
packages. The real CLI installs the hook against temporary user-owned catalog and
workspace files, then subprocesses execute its generated `command_windows` through
`cmd.exe /C` with the extra raw outer quotes used by native Codex. Cases cover CLI
help dispatch, a retained disabled command, malformed stdin, and all three missing
required custom-OAuth fields after confirming runtime eligibility. Children import
the real application, with no production mocks, replacement executable, network,
or developer credentials.

Exact source: `openai/codex` tags `rust-v0.174.0-alpha.17` and `rust-v0.177.1`,
`codex-rs/hooks/src/engine/command_runner.rs:450-564`, select COMSPEC (fallback
cmd.exe), append `/C`, and append the quoted command with `raw_arg`.
`rust-v0.174.0-alpha.17/codex-rs/hooks/src/engine/discovery.rs:694-698` selects
`command_windows` on Windows.

Native Windows execution remains pending; Linux collects these cases but excludes
them by platform, following the existing Windows component pattern. This does not
validate native Codex approval/discovery, Job Object cleanup, custom hook shells,
Desktop rendering, or a successful live routing response.

Local validation: six cases collected and skipped on Linux; Ruff lint and format
checks passed. No Windows execution result is available from this host.

Current test adds an enabled generated-command loopback selection case; native Windows execution remains to be verified on a Windows runner.
