- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_configure_scope_preserves_opt_in_boundary`
- kind: test bug
- PR: #2231

All six scope cases failed in Linux and Windows CI because managed-policy refresh
still fetched a real token after bootstrap installation was stubbed. CliRunner's
exception traceback identifies `managed_config._policy_read_token` calling
`databricks auth token --host https://other.example --profile eng --output json`.
A locally installed CLI hid this unisolated external boundary.

Isolate the managed-policy token fetch and remote policy read, preserving real
CLI dispatch, policy refresh, Codex configuration, and Desktop refresh. Scope
cases run with an empty PATH and reject every attempted subprocess, so installed
Databricks/Codex binaries cannot mask missing isolation. Failure assertions now
include CliRunner's exception traceback. Cover same-workspace candidate refresh,
all four argv identity mismatches, and decoded installed matcher/command dispatch
for success, disabled routing, and classifier failure. Remove private lock-file
existence assertions; retain edited-hook and ownership behavior coverage.

Historical: the named scope case and complete isolation matrix no longer exist; current tests exercise narrower seams.
