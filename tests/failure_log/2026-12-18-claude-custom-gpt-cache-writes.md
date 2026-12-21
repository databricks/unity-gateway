- date: 2026-12-18
- test: `tests/e2e_cuj/test_cuj9_model_sources.py::TestModelSources::test_sources_claude_smart_router_usage[ug_e2e.other_models.codex_decoy]`
- kind: caught regression
- PR: #2537

Claude's custom GPT source reported cache writes without a TTL split. The pricer billed them
at the 1-hour rate, which that source does not publish, and hid the estimate. Unsplit cache
writes now bill at the source's 5-minute rate, the same rule Codex's native writes use.
