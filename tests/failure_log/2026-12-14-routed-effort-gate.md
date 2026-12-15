- date: 2026-12-14
- test: tests/test_routed_effort_core.py, tests/test_smart_routing_effort.py
- kind: change detector
- PR: #2390

Earlier routed-effort tests pinned the level being dropped at the route, the mod
statically clamping `max` to `high`, inherited parent effort blocking the routed
level, and a Codex dependency for level lookup. The router record now gates the
level against the selected model's levels — low, medium and high for Claude and
gateway GPT models, Claude Code's routed spawns being proven only there; the
hosted table for GLM,
Kimi and DeepSeek; none for anything else — and the Claude route reads no Codex
catalog. An explicit call effort wins.
