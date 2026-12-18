- date: 2026-12-18
- test: `tests/test_codex_catalog.py::test_gemini_fallback_clears_baseline_comp_hash_while_native_gpt_keeps_its_own`
- kind: caught regression
- PR: #2272

Fallback and hosted models deep-copied Codex's `tool_mode=None` baseline (`gpt-5.5`,
`comp_hash="2911"`), which differed from native GPT-6 models (`comp_hash="3000"`). Switching
between GPT-6 and Gemini 4 Neon in Codex 0.178 triggered immediate `CompHashChanged`
auto-compaction. `_HOSTED_DEFAULTS` now clears `comp_hash` to `None` so fallback models do
not inherit an unrelated GPT baseline's compaction hash.
