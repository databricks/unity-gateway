- date: 2026-12-18
- test: `tests/test_smart_routing_savings.py::TestUsageSavings::test_claude_service_prices_unsplit_writes_from_verified_gpt_destination`
- kind: caught regression
- PR: #2206

The usage report introduced in #2206 could show no prices for a completed
Claude session routed through a custom GPT service. Unsplit cache writes
requested a one-hour price that the hosted destination does not publish.
Use the base write rate for verified hosted GPT destinations and preserve
explicit lifetimes. Missing rates for unknown destinations still suppress estimates.
