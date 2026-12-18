- date: 2026-12-18
- test: `tests/test_smart_router_demo_live_pool.py::test_demo_browser_choice` and `test_declining_demo_after_preview_preserves_budget_and_task_choice`
- kind: caught regression
- PR: #2555

Splitting the menu decision from terminal detection made explicit
comparison commands inspect stdout even when no picker could appear.
Keep the terminal check lazy so comparison flags bypass the picker and
retain the existing browser and preview behavior.
