- date: 2026-12-14
- test: `tests/test_codex_smart_routing_v2.py::TestLaunchCodex::test_app_server_launch_writes_the_first_prompt_route_command_for_its_launcher`
- kind: test bug
- PR: #2231

The v2 catalog fixture isolated the launcher's managed catalog reader but not the
shared config reader used to select available models. On an Arclet with a real
managed Codex catalog, the first-prompt command contained the developer's models
instead of the test's candidates. Both readers now use the same temporary
managed path on the existing monkeypatch stack. Product policy resolution and
the test's expected routing candidates are unchanged.
