- date: 2026-12-18
- test: `tests/test_smart_router_demo_gateway.py::test_claude_route_inventory_uses_launch_picker_and_resolves_family_aliases`
- kind: caught regression
- PR: #2491

Settings inspection passed a new keyword to a composition helper and broke the inventory test's
replacement. Inspection now preserves the bookmark marker while using the existing call interface.
