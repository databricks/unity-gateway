- date: 2026-12-22
- test: `tests/test_smart_router_demo_gateway.py::test_uc_namespace_prices_use_own_rates_and_hosted_check_remains_separate`
- kind: caught regression
- PR: #2637

Demo preflight discarded rates with equivalent source spellings. It now matches the same model keys used by its price checks.
