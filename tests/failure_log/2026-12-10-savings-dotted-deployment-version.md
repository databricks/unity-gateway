- date: 2026-12-10
- test: `tests/test_smart_routing_pricing.py::TestModelKey::test_matches_a_served_deployment_id_to_the_requested_model`
- kind: caught regression
- PR: #2247

Three-part served IDs such as `gpt-5.1.2-codex` matched the custom-service
namespace pattern, so their usage could not find the hosted model's price.
Recognize numeric deployment versions before preserving a UC namespace. The
new cases fail before the fix; cache coverage also preserves numeric schemas.
