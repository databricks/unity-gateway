- date: 2026-12-02
- test: `tests/integration/test_ug_smart_routing_hooks.py::test_smart_routing_claude_route_subagent_hook`
- kind: pending investigation
- PR: #1984

Main run 46795185495 job 143167530765 and PR runs saw empty hook responses; a separate live `routes:select` request in run 46795949829 job 143170881464 returned HTTP 503 `TEMPORARILY_UNAVAILABLE`. Failed hook requests were not recorded, so their status is not proven. The shared fail-open boundary now reports a sanitized reason; the Claude mod surfaces it while preserving original agent settings.
