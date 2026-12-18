- date: 2026-12-18
- test: `tests/test_smart_router_demo_interactive.py::test_menu_selects_comparison`
- kind: test bug
- PR: #2555

The prelaunch failure tests moved to the public command and no longer
constructed a Typer context. Restored the import still needed by the
comparison fixture to stop before paid probes.
