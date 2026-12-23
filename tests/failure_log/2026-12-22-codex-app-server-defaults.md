- date: 2026-12-22
- test: `tests/test_cli.py::TestSubcommandRouting::test_codex_server_defaults_do_not_pin_client_threads`
- kind: caught regression
- PR: #2648

The CLI applied TUI model pinning to app-server defaults before clients could
select their thread models. Recognize the server after config, profile and model
options and keep its first-prompt route. TUI pins and utility commands stay excluded.
