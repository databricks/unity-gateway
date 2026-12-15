- date: 2026-12-15
- test: `tests/integration/test_ug_codex_model_discovery.py::test_case_10_fresh_codex_uses_default_models`
- kind: test bug
- PR: #2231

The shared default-model assertion required configure's Desktop catalog even for a fresh CLI launch, which intentionally does not prepare it. Pass the journey's explicit configured/fresh condition: require exactly the Desktop catalog after configure, and no generated catalog or app reference for fresh launch. Keep native GPT discovery and unset CLI model/reasoning/catalog assertions. Offline positive and negative evidence checks cover both conditions; live Linux/Windows validation requires CI.
