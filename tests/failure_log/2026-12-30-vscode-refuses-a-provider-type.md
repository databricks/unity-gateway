- date: 2026-12-30
- test: `tests/test_agent_vscode.py::TestConfigure::test_keeps_the_installed_setup_for_a_provider_service_it_cant_use[service0-which vscode can't route to]`
- kind: change detector
- PR: #2815

The case used a Gemini Enterprise service as a provider type Copilot Chat in VS Code can't route
to. VS Code takes Copilot's provider types, which now include Gemini Enterprise, so the case uses a
custom service instead.
