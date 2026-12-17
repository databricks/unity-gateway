- date: 2026-12-17
- test: `tests/e2e_cuj/test_cuj10_overrides.py::TestCujOverrides::test_scope_and_mdm_flag_parity`
- kind: change detector
- PR: #2511

CUJ10 expected `--user` to refuse a published managed config, but #2455 changed it to apply the config to user settings. The test now checks the warning, resolved user settings and policy cache, and absence of machine-wide writes.
