- date: 2026-12-29
- test: `tests/test_provider_models.py::test_groups_models_and_keeps_the_provider_ids`
- kind: change detector
- PR: pending

The test compared a service's `base_urls` to an exact three-key dict. A provider service now also carries the generateContent base URL, which Pi's Gemini provider uses, so the expected dict gained that key. The assertion on the model groups and their provider ids is unchanged.
