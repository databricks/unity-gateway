- date: 2026-12-16
- test: `tests/test_cli.py::TestAutoConfigureOnFirstRun::test_first_codex_launch_requires_an_available_gateway_model`
- kind: test bug
- PR: #2437

The test read a developer's real Codex catalog, which now changes the launch decision. Set a private empty CODEX_HOME so the no-catalog scenario is deterministic.
