- date: 2026-12-09
- test: `tests/test_copilot_app_setup.py::TestConfigure::test_installs_the_plugin_with_the_app_rows`
- kind: change detector
- PR: #2255

The test pinned the configure note's exact wording ("open it (or restart it), then open the model
picker"). The message now says how many rows the app adds and where to find them, so the test checks
the row count, the "(Databricks)" marker and the `ug status` hint instead.
