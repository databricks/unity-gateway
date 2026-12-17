- date: 2026-12-17
- test: `tests/test_codex_owner_contract.py::test_routing_disabled_with_the_orchestrator_flag_gets_no_instruction`
- kind: change detector
- PR: #2513

The test pinned the orchestrator-flag-off, routing-off shape through one
fixed preset. The instruction follows the standing context's own gate, so
routing off entirely still never activates it.
`test_routing_off_codex_prompt_gets_no_unrouted_instruction` covers the
no-instruction contract through the shared gate.
