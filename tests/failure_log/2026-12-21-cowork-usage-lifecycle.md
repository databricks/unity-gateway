- date: 2026-12-21
- test: `tests/test_cowork_routing.py::test_cowork_translated_gpt_cache_writes_keep_base_rates`, `tests/native_claude/test_cowork_display.py::test_native_cowork_stream_display`
- kind: caught regression
- PR: #2476

Numeric Desktop aliases with a context hint lost translated-GPT base-cache-write semantics.
The Cowork pricing copy now uses the existing Claude translation identity without the context
hint, leaving the durable snapshot unchanged and preserving explicit TTL splits.
Native-host checks require one turn.step registration and top-level capability helpers; the
stream rewrite is separated from accounting in a top-level generator rather than another
handler or nested capability helper. Native validation and the host scenarios pass.
