- date: 2026-12-29
- test: `tests/test_provider_models.py::TestUnusable::test_a_vertex_service_is_refused_except_by_pi[pi]` (formerly `test_other_provider_types_and_subscriptions_are_refused[pi]`)
- kind: change detector
- PR: pending

The test pinned that Pi refuses a Vertex (`gemini_enterprise`) service. Pi now takes that provider type so it can call a Vertex service's Gemini models on generateContent, which is the intended behavior. The test now checks the refusal only for OpenCode and Kilo, and the subscription refusal still runs for every provider-models tool.
