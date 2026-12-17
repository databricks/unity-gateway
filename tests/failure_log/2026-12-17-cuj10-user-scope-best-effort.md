- date: 2026-12-17
- test: `tests/e2e_cuj/test_cuj10_overrides.py::TestCujOverrides::test_scope_and_mdm_flag_parity`
- kind: change detector
- PR: #2505

#2455 made `ug configure --user` apply a published managed config to user settings instead of refusing, but this test still required exit 1 and no agent files. Apply #2509's update: assert the user-scope self-resolve, the SP2 policy in the user cache, and that no machine or admin-only settings are written.
