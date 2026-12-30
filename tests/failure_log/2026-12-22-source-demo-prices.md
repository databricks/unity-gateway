- date: 2026-12-22
- test: `tests/test_smart_router_demo_gateway.py::test_uc_namespace_prices_reuse_verified_savings_billing_mapping`
- kind: change detector
- PR: #2637

Demo pricing previously copied a hosted alias. The test now supplies distinct source rates and checks hosted eligibility independently.
