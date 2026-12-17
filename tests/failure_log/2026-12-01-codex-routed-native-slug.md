- date: 2026-12-01
- test: `tests/integration/test_ug_smart_routing_hooks.py::test_smart_routing_codex_route_subagent_hook`
- kind: test bug
- PR: #1984

Main schedule run 46787305388 job 143140598152 rejected `gpt-6.1-sol`: the router selected the offered `system.ai.gpt-6-1-sol`, and the existing Codex catalog mapper emits the dotted native slug. The integration expectation now derives from ug's dashed-to-dotted native slug mapping, which the hook's mapper emits regardless of the runner's installed codex bundle (CI installs versions whose bundled catalog predates the offered family); component coverage pins the mapping.
