- date: 2026-12-29
- test: `tests/test_smart_routing_config.py::test_non_claude_preset_clears_only_owned_summary_environment`
- kind: caught regression
- PR: #2784

Non-Claude preset application inherited UG's Claude-only summary flag and marker. It now clears marked values and returns a restoration snapshot.
