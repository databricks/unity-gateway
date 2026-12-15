- date: 2026-12-15
- test: `tests/test_cloud.py::test_dirty_or_unpushed_checkout_installs_a_wheel_built_locally`
- kind: change detector
- PR: #PENDING

The test pinned the exact `Sandbox ug ... (installed to match your local ug)` line for a launch with no `--ug-version`. Under the new default `auto` the same wheel install is the fallback and the line reads `(installed: the image's ug 0.2.1 predates ug cloud)`.
