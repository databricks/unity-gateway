- date: 2026-12-24
- test: `tests/test_codex_desktop_routing.py::test_saved_binding_survives_process_specific_auth_command_hydration`
- kind: caught regression
- PR: #2683

Fresh real saved state and native configuration reproduced a binding digest mismatch
when adapter and hook used different PATH discovery or launcher arguments. Saved
bytes, policy, critical settings, models and hydrated non-agents fields stayed equal;
only process-derived agent auth commands changed. Both regressions failed before
production repair with digest_mismatch and no returned hook output.

Desktop now selects the entire saved workspace block with the existing state-file
selector before hydration. No keys are excluded. Workspace activation, existing
pins and installed-workspace fallback remain intact. Shared hydration/auth helpers,
proof/digest format, policy/provider/configuration/model checks and diagnostics are
unchanged. Desktop consumers do not require derived agents or base_urls.

Tests restore controlled route output for both discovery variations, preserve saved
bytes/native settings/status, and still refuse arbitrary persisted agents, base_urls,
managed_configs and new fields before routing and at final recheck. Selector and
installed fallback behavior have explicit coverage. This establishes a local source
defect; it does not establish that it caused the native CI failure or prove native
acceptance. The next native run remains required.
