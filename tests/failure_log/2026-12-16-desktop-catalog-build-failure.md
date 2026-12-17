- date: 2026-12-16
- test: `tests/test_codex_desktop_routing.py::test_failed_reconfigure_detaches_stale_desktop_catalog`
- kind: change detector
- PR: #2231

Configure now fails and preserves the existing catalog when replacement metadata is unavailable.
