- date: 2026-12-29
- test: `tests/test_agent_pi.py::TestProviderService` (every case that launches through the `start_pi` fixture)
- kind: change detector
- PR: pending

The fixture built a `ProviderModels` with only the messages, responses and chat base URLs. Pi now reads the generateContent base URL from a provider service's `base_urls` when it writes the service's config, so every launch through the fixture raised `KeyError`. The fixture now includes that URL, and it takes an optional `gemini` list that the new Vertex case uses. The existing assertions are unchanged.
