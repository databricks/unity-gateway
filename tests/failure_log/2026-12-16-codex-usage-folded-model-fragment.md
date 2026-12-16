- date: 2026-12-16
- test: `tests/e2e_cuj/test_cuj7_model_discovery.py::TestUnmanagedModelDiscovery::test_ug_codex_custom_main_smart_router_usage`
- kind: test bug
- PR: #2448

Scheduled main run 49816923084 failed both attempts at the exact-copy check of the Codex
usage answer. The native tool returned the correct report. The GPT main model's answer kept
every line and amount but dropped a folded `luna` fragment from a padded model-name
continuation row. `completed_codex_usage_reports` now lets the answer omit, but never add,
text on those folded rows; all other lines must still match exactly.
