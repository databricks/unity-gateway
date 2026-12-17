- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_real_native_payload_routes_using_transcript_and_preserves_input`
- kind: caught regression
- PR: #2231

The first implementation expected session metadata inside the native hook payload and read
the CLI-only model catalog. Real native hooks provide a transcript path instead. The runtime
now reads bounded, correlated native transcript records and Desktop's own config layers.
Lifecycle coverage also verifies that disable works after workspace state disappears and
that a failed save cannot overwrite a concurrent user edit. A new status-output assertion was
normalized for terminal wrapping (test bug); product wording was unchanged.

Historical: transcript routing remains covered; the former concurrent-save and state-loss cases are not all present.
