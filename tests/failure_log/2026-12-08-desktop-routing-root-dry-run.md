- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_root_dry_run_preserves_routing_files`
- kind: caught regression
- PR: #2231

The root `--dry-run` option did not reach invoked subcommands, so the Codex Desktop routing
control could write or remove files. The command now reads the root context's dry-run option;
argv-level tests cover enabling and disabling from both initial states and verify files stay
byte-identical.

Historical: the named byte-preservation matrix no longer exists; the current dry-run case establishes no creation.
