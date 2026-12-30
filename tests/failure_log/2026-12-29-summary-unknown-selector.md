- date: 2026-12-29
- test: `tests/test_smart_routing_config.py::test_unknown_selector_preserves_inherited_summary_environment`
- kind: caught regression
- PR: #2784

Unknown selectors cleared UG's inherited summary marker. Cleanup now occurs at launch boundaries; unknown selectors leave the environment unchanged.
