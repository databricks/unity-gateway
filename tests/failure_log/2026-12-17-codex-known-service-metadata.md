- date: 2026-12-17
- test: `tests/test_codex_catalog.py::TestKnownAiDevtoolsServices::test_known_services_use_local_metadata_without_authentication`
- kind: test bug
- PR: pending

The new test compared canonical and service metadata without accounting for the service-specific fallback description. The assertion now preserves that description and does not require an optional description on native GPT fixture entries.
