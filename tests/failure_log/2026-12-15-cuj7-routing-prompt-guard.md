- date: 2026-12-15
- test: `tests/e2e_cuj/test_cuj7_model_discovery.py::TestUnmanagedModelDiscovery::test_ug_codex_custom_main_smart_router_usage`
- kind: test bug
- PR: #2247

An offline check of the route-matching expression reproduced missing-field and
type errors for unrelated requests without a string task prompt. Validate the task
object and prompt before matching its digest, preserving the assertion that every
decision has a matching request and a valid response. Live CUJ validation remains
required; the offline check does not establish native execution.
