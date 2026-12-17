- date: 2026-12-17
- test: `tests/test_codex_catalog.py::test_custom_service_gets_hidden_system_destination_aliases`
- kind: caught regression
- PR: #0

Custom services had no catalog entries for their system destinations, allowing native Codex lookups to miss the selected metadata. Both single-destination regression cases failed before the fix; four GPT-6 Luna/GPT-5.6 Luna cases also failed against the initial single-destination-only fix. Alias every explicit system destination and its translated native GPT ID. Preserve service metadata for the first destination; use known bundled metadata for additional destinations, otherwise the service metadata. Keep requested and first-selected-service precedence, skip non-system destinations, and retain bundled entries without duplicate aliases. PR number is unassigned; no PR was opened for this local change.
