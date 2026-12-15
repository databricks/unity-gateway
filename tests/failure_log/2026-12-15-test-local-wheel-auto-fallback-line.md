- date: 2026-12-15
- test: `tests/test_cloud.py::test_local_wheel_is_reused_only_for_identical_contents`
- kind: change detector
- PR: #PENDING

The default launch now takes auto's fallback, so the reused-wheel line reads `(installed: the image's ug 0.2.1 predates ug cloud)` instead of `(already matched)`. The cache-hit behavior (one install command) is unchanged.
