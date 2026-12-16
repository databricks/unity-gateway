- date: 2026-12-16
- test: `tests/test_codex_desktop_routing.py::test_cli_refresh_rebinds_when_only_candidates_change`
- kind: change detector
- PR: #2231

Removing a workspace model now changes catalog membership as well as the routing binding.
