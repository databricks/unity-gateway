- date: 2026-12-18
- test: `tests/test_codex_catalog.py::test_hosted_profiles_clear_baseline_comp_hash_while_native_gpt_keeps_its_own`
- kind: caught regression
- PR: #2272

Hosted models deep-copied Codex's `tool_mode=None` baseline (`gpt-5.5`, `comp_hash="2911"`),
which differed from native GPT-6 models (`comp_hash="3000"`). Switching between GPT-6 and
Gemini 4 Neon in Codex 0.178 triggered immediate `CompHashChanged` auto-compaction. Entries
matching a known hosted profile now set `comp_hash` to `None`; unknown-model fallback entries
are unchanged.
