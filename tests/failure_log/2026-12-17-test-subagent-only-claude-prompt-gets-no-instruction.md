- date: 2026-12-17
- test: `tests/test_codex_owner_contract.py::test_subagent_only_claude_prompt_gets_no_instruction`
- kind: change detector
- PR: #2513

The test pinned the subagent-only Claude delivery through one fixed preset.
A Claude root whose revision carries no per-prompt route keeps its standing
delivery. `test_v0_revision_with_a_routing_launch_makes_no_router_call`
covers the standing delivery with no router call.
