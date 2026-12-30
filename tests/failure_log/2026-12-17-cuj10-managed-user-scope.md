- date: 2026-12-17
- test: `tests/e2e_cuj/test_cuj10_overrides.py::TestCujOverrides::test_scope_and_mdm_flag_parity`
- kind: change detector
- PR: #2484

This is a historical validation record from this PR's CI run 50151597334. It
expected `ug configure --user` to refuse the managed workspace, but #2455
intentionally applies the resolved configuration to per-user settings. The
corrected test is already in this PR's base: it checks success, SP2's resolved
override policy, saved user scope and user agent files, while retaining the
checks against machine writes and unresolved override data. This record adds no
configure-scope behavior change.
