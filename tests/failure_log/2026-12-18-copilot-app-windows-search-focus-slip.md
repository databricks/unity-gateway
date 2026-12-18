- date: 2026-12-18
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: test bug
- PR: #2423

A Windows run failed twice on the model picker. First "The model picker stayed open after the
pick": the two Escapes after the pick left the picker's top menu open, the first one going to the
search box's text. Then, on the rerun, "The model search never showed 'Claude Haiku 4.5'": the
search box held only "C" and the picker had switched to another model, because focus slipped from
the search box onto the list after the first key and the typed space picked the focused row. On
Windows the journey now searches for one word of the model's name (no space to pick a row), types
it once more over the box's text when it doesn't show, and presses one more Escape when the picker
is still open after a pick.
