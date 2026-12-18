- date: 2026-12-18
- test: `tests/test_codex_remote_savings.py::test_discovery_reads_only_own_live_workspace_publication`
- kind: change detector
- PR: #2477

Main now requires the caller to pass its prompt-route rate-wait decision to
the savings launch helper. The remote-session fixture omitted that argument
and failed during setup. It now explicitly passes false for its savings-only
app-server. The existing discovery test fails without the argument and passes
with it; its publication and workspace assertions are unchanged.
