- date: 2026-12-17
- test: `tests/test_cowork_routing.py::test_cowork_usage_report_renders_long_model_in_markdown_tables`
- kind: caught regression
- PR: #2476

Cowork rendered the terminal-width usage table as Markdown, collapsing spaces and
interpreting underscores as emphasis. The Cowork report now uses the same escaped
Markdown table format as its routing logs while retaining the terminal report for Codex.
