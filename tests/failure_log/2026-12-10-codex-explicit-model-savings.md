- date: 2026-12-10
- test: `tests/e2e_cuj/test_cuj7_model_discovery.py::TestUnmanagedModelDiscovery::test_ug_codex_custom_main_smart_router_usage`
- kind: caught regression
- PR: #2247

The native custom-main journey completed routed work but had no price for its explicit
`--model`: the launch refreshed only its saved/default model and routing candidates.
Include the explicit model in the existing asynchronous price refresh.
Existing launch lifecycle cases now check custom split, equals and
short model arguments. The split-argument regression failed before the source fix.
The native journey still needs a passing run on the corrected revision.
