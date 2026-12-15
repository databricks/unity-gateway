- date: 2026-12-10
- test: `tests/e2e_cuj/test_cuj7_model_discovery.py::TestUnmanagedModelDiscovery::test_ug_codex_custom_main_smart_router_usage`
- kind: test bug
- PR: #2247

The new savings journey selected CUJ3's custom catalog, but the active recipe rejects
its Kimi service and requires more than the remaining GPT candidate. It failed during
startup validation, before any pricing behavior could run.

The journey now uses CUJ7's existing custom GPT main model with the unmanaged hosted
routing catalog. It retains completed parent/child tasks, paired gateway responses,
native usage totals, model rows and the startup-validation assertion. No workspace or
recipe is changed. This exercises custom main-model billing; custom-child billing
remains covered by component tests and has no successful live result yet.
