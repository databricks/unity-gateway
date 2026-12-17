- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_normal_codex_configure_controls_catalog_after_opt_in`
- kind: caught regression
- PR: #2231

Ordinary configure rebuilt the UG-owned catalog without code-mode collaboration while
Desktop routing remained enabled. Refresh now reapplies collaboration to an existing
UG-owned user catalog without rebuilding candidates, recreating removed catalogs, or
changing managed catalogs. The configure regression also checks GPT v2/tool-mode metadata.

Historical: current configure renders a separate Desktop catalog with collaboration metadata; the former named test no longer exists.
