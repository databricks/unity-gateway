- date: 2026-12-18
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: test bug
- PR: #2423

The first Windows run to reach the model picker failed with "The model picker never listed its
Model submenu": UIA Invoke on the picker button only showed its "Model & reasoning" tooltip, four
times. On Windows the driver now opens the picker as on macOS: it focuses the composer and presses
the picker's own shortcut, Ctrl+Shift+E, with real key presses.
