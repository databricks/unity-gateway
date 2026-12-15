- date: 2026-12-10
- test: `tests/e2e_cuj/test_cuj7_model_discovery.py::TestUnmanagedModelDiscovery::test_ug_codex_custom_main_smart_router_usage`
- kind: test bug
- PR: #2247

Review found that the hosted-child assertion normalized every identifier to a
`system.ai.` prefix before checking it, so it also accepted custom services.
Check the recorded routing decision directly. The native journey still requires
completed parent/child work and matching gateway responses.
