- date: 2026-12-01
- test: Claude gateway catalog refresh and routed launch regression tests
- kind: caught regression
- PR: #1951

Bound the launch refresh, reuse its scoped catalog for routing, keep identity headers off the UG request, and record its duration separately.
