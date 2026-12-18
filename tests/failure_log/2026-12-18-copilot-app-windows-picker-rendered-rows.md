- date: 2026-12-18
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: test bug
- PR: #2423

Once the Windows picker opened, its Model submenu listed Databricks rows, but not the Claude Haiku
4.5 and GPT 6 Luna test rows: UI Automation sees only the rows the submenu's scrolled list has
rendered, and those two come after the first dozen. On Windows the journey now types the model's
name into the submenu's model search before it looks for the row, both for the picker check and
for each pick.
