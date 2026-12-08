- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_native_compatible_models_use_exact_catalog_ids`
- kind: test bug
- PR: pending

The new component test imported a helper from the wrong routing module and then asserted a
catalog containing a valid GLM would reject it. The test and import were corrected; no existing
product behavior changed.
