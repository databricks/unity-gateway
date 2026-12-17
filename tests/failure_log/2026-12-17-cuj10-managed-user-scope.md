- date: 2026-12-17
- test: `tests/e2e_cuj/test_cuj10_overrides.py::TestCujOverrides::test_scope_and_mdm_flag_parity`
- kind: change detector
- PR: #2484

CI run 50151597334 expected `ug configure --user` to refuse the managed workspace.
#2455 intentionally applies the resolved configuration to per-user settings, so the
command succeeded and the stale exit-code assertion failed. Require success, SP2's
resolved override policy, saved user scope and user agent files while preserving
the checks against machine writes and unresolved override data.
