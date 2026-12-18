- date: 2026-12-18
- test: `tests/test_smart_router_demo_interactive.py::test_live_session_rejects_incompatible_options`
- kind: test bug
- PR: #2555

Typer split the option name across ANSI style spans in CI. The command
returned the expected usage error, but the raw text comparison missed the
flag. Decode the styled output before checking the visible option name.
