- date: 2026-12-11
- test: `tests/test_smart_router.py::test_failed_reviewer_route_is_declined_when_cheaper_model_is_not_established`, `tests/test_smart_router.py::test_reviewer_is_allowed_while_price_refresh_is_unavailable`
- kind: change detector
- PR: #2358

The consolidated parent changed router-outage handling to apply the reviewer price gate to the fallback: unknown prices keep the spawn, while a known-priced root fallback is declined. Three extracted cases still expected denial with no prices. Give the denial-only case a known-priced root. In both pending/failed refresh cases, first assert that an outage with unavailable prices keeps the spawn, then publish root pricing to the workspace-scoped cache the routing wrapper reads and retain the original denial assertion. No original assertion is removed or weakened.
