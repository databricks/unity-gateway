- date: 2026-12-22
- test: `tests/test_codex_exec_smart_routing.py::test_exec_launch_classification`, `tests/test_cloud.py::test_codex_command_locates_first_native_command`
- kind: caught regression
- PR: #2650

Image filenames named `review` or `help` were mistaken for exec subcommands,
silently disabling routing before the scanner reached the native separator.
Cloud command detection also treated additional image values as commands.
Six regression cases failed before the fix. Both launch classifiers now use
shared option consumption: split image options consume multiple filenames;
equals and attached short forms consume one, matching native Codex 0.179.0.
Regression cases preserve real review/help exclusions, separators, repeated
image options, unsupported modes, Typer forwarding and explicit opt-out.
