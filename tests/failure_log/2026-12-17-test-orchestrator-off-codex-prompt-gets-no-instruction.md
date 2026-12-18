- date: 2026-12-17
- test: `tests/test_codex_owner_contract.py::test_orchestrator_off_codex_prompt_gets_no_instruction`
- kind: change detector
- PR: #2513

The test pinned the orchestrator-off Codex answer through one fixed preset.
With the orchestrator off no verdict of any kind is injected, exactly as
before. `test_prompt_route_revision_off_toggles_make_no_router_calls` covers
the orchestrator-off toggle on both agents.
