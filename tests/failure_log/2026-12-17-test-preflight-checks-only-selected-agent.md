- date: 2026-12-17
- test: `tests/test_smart_router_demo_runner.py::test_cli_preflight_uses_both_harnesses_and_no_verifiers`
- kind: change detector
- PR: #2516

Preflight probes only the requested demo agent, so a Claude run never pays for Codex probes.
