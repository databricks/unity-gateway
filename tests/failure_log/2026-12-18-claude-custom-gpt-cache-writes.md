- date: 2026-12-18
- test: `tests/e2e_cuj/test_cuj9_model_sources.py::TestModelSources::test_sources_claude_smart_router_usage[ug_e2e.other_models.codex_decoy]`
- kind: caught regression
- PR: #2537

Claude's custom GPT service reported cache writes without a TTL split. The pricer
used the one-hour rate without consulting the verified backing model; it now uses
the verified GPT base-write semantics while preserving explicit TTL splits.
