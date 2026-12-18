- date: 2026-12-17
- test: `tests/test_codex_catalog.py::TestKnownAiDevtoolsServices::test_other_services_still_resolve_destination_metadata`
- kind: caught regression
- PR: #2494

A known alias with the existing `[1m]` context hint still fetched model-service metadata. The alias lookup now strips the hint while preserving the requested catalog ID. Unknown services still strip the hint only for their HTTP lookup.
