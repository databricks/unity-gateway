- date: 2026-12-18
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: test bug
- PR: #2423

The first Windows run to get past the app's restart timed out waiting for `ug status` to say
`models registered (app 1.7.0)`. It said `models registered`: ug reads the app's version from its
bundle on macOS and from its package on Linux, and the Windows install records none. The journey
now expects the version only on macOS.
