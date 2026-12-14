- date: 2026-12-08
- test: `tests/test_claude_smart_routing_v2.py::TestInstalledSkillYield`
- kind: change detector
- PR: #2200

The class's `_context` helper compared the hook's `additionalContext` byte for byte. Claude's
orchestrator context now starts with an id line that marks a delivered copy, so the helper strips
that line with `orchestrator.strip_context_id` before comparing; the assertions are unchanged.
