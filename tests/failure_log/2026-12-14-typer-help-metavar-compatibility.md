- date: 2026-12-14
- test: `tests/test_cli.py::TestHelp::test_help_groups_commands_by_workflow`
- kind: caught regression
- PR: #2231

The type-check gate rejects a direct reference to `TyperOption.make_metavar`
after Typer moved to `display_type_rich`. The existing compatibility branch
already prefers the new API at runtime. Resolve the fallback dynamically too,
preserving help on both APIs without referring to a removed class attribute.
The existing grouped-help checks retain their output assertions.
