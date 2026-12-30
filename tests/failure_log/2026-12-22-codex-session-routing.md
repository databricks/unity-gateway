- date: 2026-12-22
- test: `tests/test_cli.py::TestSubcommandRouting::test_codex_native_options_keep_subagent_routing`
- kind: caught regression
- PR: #2648

Unity Gateway disabled routing when a Codex launch included a session
command or a separate directory argument. The classifier now recognizes
native session commands and option values. Local-only launches keep their
arguments and use the routing hooks when the preset supports it.
