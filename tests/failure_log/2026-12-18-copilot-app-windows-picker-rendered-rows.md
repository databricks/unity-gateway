- date: 2026-12-18
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: test bug
- PR: #2423

Once the Windows picker opened, its Model submenu listed Databricks rows, but not the Claude Haiku
4.5 and GPT 6 Luna test rows: UI Automation sees only the rows the submenu's scrolled list has
rendered, and those two come after the first dozen. On Windows the journey now types the model's
name into the submenu's "Search models" box, waits until the rows stop changing, and only then
looks for the row: for the picker check, for each pick, and for the check after revert that no
Databricks row is left. Typing without focusing that box first only scrolled the list.
