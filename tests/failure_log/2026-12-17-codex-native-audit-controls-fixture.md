- date: 2026-12-17
- test: `tests/test_codex_smart_routing_v2.py::test_interposer_audits_native_spawn_without_delaying_tui`
- kind: test bug
- PR: #2288

The new fixture used unsupported routing-control keys, so the enabled case was rejected as malformed. It now imports the product constants. The corrected regression was rerun against the preceding product revision and the candidate; the original failed attempt is retained in the validation evidence.
