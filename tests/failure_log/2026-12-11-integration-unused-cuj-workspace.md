- date: 2026-12-11
- test: `tests/test_integration_contract.py::test_dedicated_cuj_ci_runs_each_discovered_file_on_its_own_runner`
- kind: change detector
- PR: #2341

The workflow assertion required the unused `UG_CUJ1_WORKSPACE` secret. CUJ workspaces
come from test classes, so removing that unused environment entry left suite behavior
unchanged. The runner contract remains covered; explicit credential boundaries are
checked in `test_integration_secrets.py`.
