- date: 2026-12-21
- test: `tests/native_claude/test_cowork_display.py::test_native_cowork_stream_display`
- kind: caught regression
- PR: #2476

Numeric Desktop aliases with a context hint lost cache-write pricing. The current source-rate
path normalizes encoded models without changing their durable snapshots; numeric alias pricing
is no longer covered by a dedicated test.
Native-host checks require one turn.step registration and top-level capability helpers; the
stream rewrite is separated from accounting in a top-level generator rather than another
handler or nested capability helper. Native validation and the host scenarios pass.
