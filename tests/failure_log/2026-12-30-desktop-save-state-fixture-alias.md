- date: 2026-12-30
- test: `tests/test_agents_commands.py::test_state_write_fixtures_restore_cold_desktop_alias`
- kind: test bug
- PR: #2683

Run 52856664533 Linux shard 17 attached a session-scope fixture teardown error to
the last of four skipped native WPF cases. Independent exact-artifact projection
found zero environment keys and one leaked Mock attribute,
ucode.agents.desktop.codex_routing.save_state, validated against its source AST.
The XML type attribute was absent; no Failed/ExceptionGroup type was inferred.
This was not a native WPF execution failure.

Both tests/test_agents_commands.py and tests/test_cli.py no_state_writes fixtures
mocked ucode.state.save_state before configure_shared_state lazily imported the
Desktop routing module's workspace-preference constant. That module also imports
save_state by value, retaining the fixture Mock after the source was restored.
Separate fresh pytest processes running one original workspace-configuration test
from each owner reproduce the guard failure and retained Mock.

Patch the Desktop alias first, then its source, on each existing monkeypatch undo
stack. This initializes the by-value alias while the source is real, mocks both
write paths during the test, and restores both real functions during teardown.
No product import, state writer or fixture-isolation guard changes or exemptions.
All original assertions remain. New fresh-process cases run the actual owning
tests and guard, and check both pytest success and alias identity/non-Mock state
after teardown; before they fail for both owners, after they pass. No raw values,
private error body, native probe, functional retry or new dependency is added.

The verified Linux 17/24 owner units pass, along with the complete agents-command,
fixture-guard and failure-log modules. Broader local CLI attempts hit their command
bounds; a serial first-failure diagnostic found an existing routing-selection
assertion that fails with an identical message under the original fixtures too.
That unrelated baseline failure stays unchanged; no full-CLI or native-WPF pass is
claimed from this fixture repair.
