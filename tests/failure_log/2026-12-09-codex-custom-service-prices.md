- date: 2026-12-09
- test: `tests/test_codex_savings.py::test_custom_services_price_completed_native_usage_after_background_refresh`
- kind: caught regression
- PR: #2247

The component test reproduces an unavailable usage estimate after completed GPT and GLM
responses through custom UC model services. The endpoint-rates API accepts only system.ai
services, and Codex rejected custom GPT cache-write counts before its background prices arrived. Resolve every primary
and fallback to one hosted billing model before copying its rates, and retain native counts
until that model establishes cache-write pricing. Ambiguous and external services remain
unpriced. The component case failed in both native collaboration modes before the fix.
It also verifies that dotted hosted destination IDs reach endpoint-rates unchanged; normalizing
them before the request can leave the service unpriced.
