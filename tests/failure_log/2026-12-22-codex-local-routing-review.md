- date: 2026-12-22
- test: `tests/test_cli.py::TestSubcommandRouting::test_warns_once_and_launches_unrouted_when_version_leaves_codex_unrouted`, `tests/test_codex_smart_routing_v2.py::test_local_codex_tui_keeps_native_args_and_subagent_hooks`, `tests/test_codex_config.py::TestIsCodexInteractiveLaunch`
- kind: caught regression
- PR: #2648

Local Codex launches checked a managed preset even for legacy routing flags,
silently skipped unsupported routing, and omitted the fresh startup model.
Resumed full-auto launches also ignored their permission override, and image
classification consumed only one path. Focused regressions preserve those choices.
