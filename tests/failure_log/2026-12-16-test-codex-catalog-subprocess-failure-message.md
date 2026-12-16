- date: 2026-12-16
- test: `tests/test_codex_catalog.py::test_subprocess_failure_never_falls_back`
- kind: change detector
- PR: pending

The test matched one message ("Upgrade the active Codex") for every subprocess
failure, including `FileNotFoundError`. `--skip-installs` machines provision
without Codex installed, and the published-run warning should say the agent is
missing rather than suggest an upgrade, so `prepare_codex_catalog` now raises a
"Codex is not installed" RuntimeError for `FileNotFoundError` while every other
subprocess failure keeps the upgrade guidance. The test now maps each error to
its expected reason; the no-fallback contract (RuntimeError, no gateway
discovery) is unchanged.
