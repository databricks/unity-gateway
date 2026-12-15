- date: 2026-12-15
- test: `tests/test_cloud.py::test_failed_local_build_stops_before_any_sandbox`
- kind: change detector
- PR: #PENDING

The test relied on the old default `local` resolving (and failing) before any Sandbox was created. `auto` resolves its fallback plan only after probing the Sandbox image's ug, so the failure now happens after creation. The test passes `--ug-version local` to keep asserting the stop-before-any-Sandbox property of the explicit mode.
