- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_managed_hook_routes_without_user_setup_and_honors_off`
- kind: test bug
- PR: #2231

The first-user scenario omitted the machine policy that supplies its explicit Kimi candidate, while the controlled router selected Kimi. The fixture now includes the real policy input and checks selection from that configured list rather than expecting an unoffered GPT model.
