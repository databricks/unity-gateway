- date: 2026-12-12
- test: `tests/test_codex_smart_routing_v2.py::TestLaunchCodex::test_app_server_passes_orchestrator_root_and_price_cache`
- kind: change detector
- PR: #2334

The app-server price cache moved from a launch directory to a persistent workspace-keyed directory. The root-model test now checks the new path and isolates that cache per case.
