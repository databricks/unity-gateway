- date: 2026-12-16
- test: `tests/test_background_service.py::test_unused_saved_claude_port_is_replaced`, `tests/test_background_service.py::test_explicit_background_port_cannot_reserve_claude_port`, `tests/test_background_service.py::test_legacy_listener_urls_survive_a_reserved_port_conflict`
- kind: caught regression
- PR: #2420

The background service could reclaim Claude's reserved port from saved settings or
an environment override. It now replaces an unused saved port and rejects an explicit
override. If existing clients use the old port, UG preserves their settings and
reports how to reconfigure them before Claude takes the port.
