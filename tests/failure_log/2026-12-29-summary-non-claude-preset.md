- date: 2026-12-29
- test: `tests/test_smart_routing_config.py::test_non_claude_preset_clears_only_owned_summary_environment`
- kind: caught regression
- PR: #2784

Non-Claude launches inherited UG's Claude-only summary flag and marker. The original preset test was retired; agent dispatch now tests restoration, while preset application leaves summary settings unchanged.
