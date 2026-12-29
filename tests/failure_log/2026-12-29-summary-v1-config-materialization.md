- date: 2026-12-29
- test: `tests/test_smart_routing_config.py::test_compact_v1_apply_config_materializes_and_restores_summary_flag`
- kind: caught regression
- PR: #2784

The v1 preset applied routing flags without enabling summary suppression or registering its base revision. Preset application now materializes the launch setting and snapshots its prior state.
