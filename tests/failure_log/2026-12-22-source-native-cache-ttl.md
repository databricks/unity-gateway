- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_unknown_native_cache_write_ttl_is_not_guessed_from_prices`
- kind: change detector
- PR: #2637

The fixture passed a removed hosted billing field to the pricer. The native cache-write assertions retain the same rates and expected amounts.
