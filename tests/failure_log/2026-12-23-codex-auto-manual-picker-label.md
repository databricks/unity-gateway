- date: 2026-12-23
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujAutoModelPicker::test_codex_auto_picker_selects_main_model_for_completed_task`
- kind: test bug
- PR: #2674

The native Codex picker rendered `GPT-6 Luna` while its catalog used `GPT-6-Luna`.
The manual-model step now identifies a unique model row without assuming the two labels
use identical separators; completed-task and routing assertions remain unchanged.
