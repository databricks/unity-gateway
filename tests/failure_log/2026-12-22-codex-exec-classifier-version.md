- date: 2026-12-22
- test: `tests/test_cli.py::TestSubcommandRouting::test_codex_model_before_subcommand_routes_only_exec`
- kind: test bug
- PR: #2650

The command-shape test relied on the machine's installed Codex version. After
adding the intentional version fallback, Linux CI without an identifiable Codex
correctly ran exec unrouted. The shape test now supplies a supported version
verdict; separate exec fallback tests retain old and unknown-version coverage.
