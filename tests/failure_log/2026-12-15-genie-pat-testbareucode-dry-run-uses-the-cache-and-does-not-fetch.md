- date: 2026-12-15
- test: `tests/test_cli.py::TestBareUcode::test_dry_run_uses_the_cache_and_does_not_fetch`
- kind: caught regression
- PR: #2414

A Genie PAT check was placed in the root callback instead of configure. Moving it into configure restores the original launch path and rejects invalid setup before writes.
