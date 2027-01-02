- date: 2026-12-30
- test: `tests/test_smart_routing_config.py::test_enabled_version_selects_shared_preset_over_legacy_flags`
- kind: change detector
- PR: #2829

The default now disables Claude progress summaries. The test expects the launch flag and its restoration marker for Claude.
