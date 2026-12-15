- date: 2026-12-11
- test: `tests/test_cowork_routing.py::test_failed_on_authentication_leaves_routing_off`
- kind: caught regression
- PR: #2290

Explicit on wrote enabled controls before authentication. An OAuth or PAT failure
left status reporting on and allowed child hooks to retry authentication. Both
regression cases failed before the fix. Reset controls to off when authentication
raises; later explicit on can still succeed. No automatic recovery was added.
