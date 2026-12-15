- date: 2026-12-11
- test: `tests/test_cloud.py::test_delete_requires_explicit_yes_to_skip_confirmation`
- kind: change detector
- PR: #2344

`ug cloud delete` now asks for confirmation itself (typer.confirm) and always passes
`--auto-approve` to the Databricks CLI, because a CLI prompt after a remote TUI session can sit on
a tty left in raw mode (live evidence: CR echoed as `^M`). The old test asserted the CLI flag was
absent without `--yes`; it is now `test_delete_asks_ug_and_only_yes_skips_the_prompt`, driving
the y/n answers through the runner and asserting the CLI never runs when declined.
