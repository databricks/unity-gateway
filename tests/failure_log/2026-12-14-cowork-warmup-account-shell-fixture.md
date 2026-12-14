- date: 2026-12-14
- test: `tests/test_cowork_connector_trace.py::test_warm_shared_backend_answers_initialize_through_the_profile_connector`
- kind: test bug
- PR: #2378

The warm-up initialization and signal tests inherited the runner's account shell and PATH.
A relative/empty PATH component, nologin shell or slow login startup could skip the connector
before the behavior under test ran. On `fceb5ad0`, the initialization test failed with
`PATH=/bin:` because the artifact lacked `defaultEnvironment`.

A shared fixture now supplies a controlled shell and absolute PATH. A temporary Python
startup module changes only the external account-shell lookup in child interpreters, including
the checker below the signal-test parent. Each test verifies that shell ran. Connector
processes, initialization and signals remain real; production PATH derivation is unchanged.
