- date: 2026-12-24
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujAutoModelPicker::test_codex_auto_picker_selects_main_model_for_completed_task`
- kind: test bug
- PR: #2680

The test selected the Auto main model in Codex's native `/model` picker by exact
substring of the model catalog's `displayName`, and Codex 0.180.0 began rendering
picker rows with the label's separators reformatted ("GPT-6-Luna" → "GPT-6 Luna"),
so no row matched and `choose` failed with "Menu does not offer GPT-6-Luna". No
product change was involved; the harness-latest lane simply ran the newest Codex.
The fix matches the row on separator-insensitive label identity
(`choose_catalog_label`) while the "Choose the main model" question UI, which still
renders the catalog label verbatim, keeps its exact match. Offline PTY regressions
replay both renderings and keep a non-matching label failing.
