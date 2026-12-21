- date: 2026-12-17
- test: `tests/test_codex_owner_contract.py::test_subagent_only_codex_prompt_gets_the_delegate_instruction`
- kind: change detector
- PR: #2513

The test pinned the subagent-only Codex instruction through one fixed preset.
The forced delegation instruction now follows the shared revision gate, so a
routed Codex session whose revision carries no per-prompt route still gets it.
`test_v0_revision_with_a_routing_launch_makes_no_router_call` covers the
instruction with no router call, no claim and no pinned pick.
