- date: 2026-12-22
- test: `tests/test_smart_router_demo_session_integrity.py::test_app_server_routes_but_native_exec_stays_out_of_demo_routing`
- kind: change detector
- PR: #2651

The previous expectation followed the helper's explicit-prompt boolean, allowing a
single-word exec after UG's forwarding separator. Codex still treats it as a native
headless command. Require rejection of that shape, retain rejection of JSON exec
tasks, and cover a second native separator that makes exec a literal TUI prompt.
The demo's uncontrolled-headless manifest safety guard remains unchanged.
