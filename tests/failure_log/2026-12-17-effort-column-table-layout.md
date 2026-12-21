- date: 2026-12-17
- test: `tests/test_smart_router_session_log.py::test_render_table_formats_age_and_collapses_whitespace`
- kind: change detector
- PR: #2496

The test pinned the exact five-column layout of the `/smart-router` logs table. The product
now lists the routed effort in a new EFFORT column so both harnesses show it in the overview,
which shifts every column and narrows the task column by eight characters. The layout
assertions were recomputed for six columns, `test_render_table_shrinks_task_column_to_fit_the_box`
gained the new widths, and `test_render_table_shows_the_recorded_effort` covers the level
itself. `tests/test_smart_router_logs_cli.py` header, markdown-header and validation-row
assertions changed for the same reason.
