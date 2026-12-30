- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_workflows_give_each_target_only_its_own_secrets`
- kind: test bug
- PR: #PRNUM

The test required the harness workflows not to pass any `STAGING_` secret, on the belief that the
shared job would read them from its `staging` environment by itself. A called workflow gets an
environment secret only when its caller passes it by name, so the first staging run saw all three
as empty. The test now requires each caller to pass them and the shared workflow to declare them.
