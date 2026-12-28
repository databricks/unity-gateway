- date: 2026-12-28
- test: `tests/test_cli.py::TestConfigureSharedStateAntigravityListing::test_configure_modes_save_the_listing_for_a_per_user_agent`
- kind: test bug
- PR: #2726

The bare and `--user` cases of this new test failed on CI and passed locally. They left the
managed-policy read unstubbed, which runs the `databricks` CLI; unit-test runners don't have it.
The test now stubs that read.
