# Instructions for agents editing tests

Read `README.md` and `integration/README.md` before adding, removing, or changing
tests. Keep work scoped to the behavior requested by the user.

## Test ownership

Every pytest test function/method must have exactly one
`@pytest.mark.owner(test_owner=TestOwner.MEMBER)` declaration. Import `TestOwner`
from `tests.owners` and select the collaborator responsible for maintaining the case.
Use enum members rather than strings. Add new collaborators to that enum when needed.
Ownership validation runs during collection, including for skipped, quarantined and
deselected cases and every parametrized instance. Do not combine a class/module owner
with a function owner: inherited duplicate ownership is rejected. The premerge static
check requires ownership on each function/method and rejects class/module ownership.
Run `uv run python -m tests.owners` before submitting; CI Checks runs the same scan
across all suites without imports, platform prerequisites or credentials. Embedded synthetic
tests for plugin self-checks need owners only when loading the ownership plugin.

## Categories

- Existing unit/component tests may use focused mocks. Do not move their global
  fixtures into integration or rewrite them all as part of a narrow fix.
- `integration/` tests installed ug with real agents and the real
  `UCODE_TEST_WORKSPACE` already used by e2e. The following rules cover every
  test, helper, and fixture in that directory.
- Unit/component tests for changes affecting configuration, agent setup/launch,
  or managed/user settings should cover bare `ug configure`,
  `ug configure --global`, and `ug configure --user` (see `tests/test_cli.py`),
  asserting each mode's expected behavior or documented skip/refusal when a
  feature is user-only under `--global`. In `integration/`, keep scope-specific
  live coverage in `tests/integration/test_ug_configure_scope.py` (or targeted
  scope CUJs when end-to-end scope behavior changes) rather than duplicating
  unrelated CUJs across all three modes or expanding into a broad
  configure-option matrix (`--global` live runs require passwordless `sudo`, a
  shared `/opt` install, and Linux/macOS).

## Integration rules: no test hacks

1. **No mocks or monkeypatching.** No `monkeypatch`, `pytest.MonkeyPatch`,
   `unittest.mock`, `Mock`, `MagicMock`, `patch`, replacement executables, fake
   HTTP services, import substitution, or runtime alteration of application code.
2. **Do not import application internals.** Exercise installed `ug` / `ucode`
   and agent commands through subprocesses. Do not call config writers,
   launchers, parsers, authentication helpers, or state helpers directly.
3. **Create ug state through public CLI commands.** Never hand-write ug state,
   cached discovery, or generated gateway config to get past setup. Ordinary
   input files and pre-existing user-owned settings are valid scenario inputs;
   identify them clearly and assert their preservation.
4. **No production changes just to make tests pass.** No test-only environment
   switches, special server branches, disabled validation, privileged-path
   overrides, or hardcoded success. Real bugs require normal production fixes
   and regression coverage. Report failures instead of concealing them. The sole
   exception is the `managed_fixture` marker: it uses the built-in
   `UCODE_MANAGED_CONFIG_STUB` hook to inject the admin CodingAgentConfig INPUT so the
   real `ug configure` path runs against a known config on the common managed workspace.
   Every injected config is a checked-in JSON file in `fixtures/managed_config/` (the GET
   shape of one CodingAgentConfig), so `ug configure --file` (#866) can replace the hook
   mechanically. The gateway, agent binaries, ug internals, and ug state stay real; the
   config fetch/wire contract is covered by unit tests and the read-only `e2e_cuj/` CUJs;
   and the hook must never be used to disable validation or conceal a failure.
5. **Real responses and binaries.** Pin requested ug and agent versions. Never
   substitute a missing binary/service. Reuse explicit e2e workspace/auth settings;
   never pick a developer's Databricks profile automatically.
6. **Fail honestly.** Missing prerequisites/capabilities, timeouts, protocol errors,
   and unexpected nonzero exits fail. Do not add skips, xfails, broad exception
   suppression, task retries, or weaker assertions to make CI green. Report
   deliberately selected subsets explicitly.
7. **Assert observable behavior.** Use actual files, structured final agent
   results, exit status and protocol exchanges. Process startup, banners, echoed
   input, or nonempty output alone do not establish a successful task.
   A prompt asking for one subagent or tool call does not guarantee an exact call
   count or order. Native recovery and agent planning can add calls. Require relevant
   evidence, correlate every matching request with its response, and validate every
   decision instead of selecting the first success. Use exact counts only for an
   explicit cardinality contract, such as no routing when disabled or one selection
   per routing response. Keep task completion and model/policy checks intact.
8. **Isolate through processes and environments.** Fresh homes, working directories,
   package environments and explicit subprocess `env` are allowed. Do not mutate
   pytest's environment to redirect imported modules. Avoid developer config,
   credentials, OS-managed paths and installed tools.
9. **Bound and clean up work.** Give every process a timeout and explicit stdin;
   reap children on failure. Do not swallow timeouts or leave servers running.
   Keep live prompts small. Record models used by explicit-model scenarios;
   normal boot should use the workspace's own configuration.
10. **Evidence without secrets.** Record versions, dependencies, command shape,
    exit codes and redacted diagnostics. Never archive tokens, credential files,
    complete environments or developer homes.
11. **Drive the real TUI.** PTYs and terminal screen parsers are allowed. Handle
    onboarding and trust through visible UI choices and actual keystrokes; never
    seed onboarding completion, intercept model traffic, or replace a TUI with
    print/exec mode while claiming interactive coverage. Require an interactive
    prompt and observable input/exit behavior. Boot is not first-prompt inference.
12. **Short random ids.** Generate run ids, markers and file values with
    `fresh_id()` from `integration/utils/evidence.py`. Models drop characters
    when copying longer ids into tool calls.

`configure` no longer runs a post-configure agent probe (the deprecated
`--skip-validate` flag is accepted as a no-op); task tests still require a real
independently asserted task. Configuration alone must never be presented as
inference coverage. Do not add shortcuts around the behavior a test claims to
exercise.

## Add / modify / remove

### Required integration test format

- Organize the suite around complete user journeys, with explicit names
  such as `test_ug_configure_claude_databricks` or
  `test_smart_routing_codex_first_prompt`. Do not hide the agent/provider behind
  generic parametrization in these tests.
- Every test has a docstring with **Scenario:** and **Expected:**. State what the
  user does and the observable evidence required for success, including limits.
- Keep the configure command, launch, task, and assertions visible in the test.
  Fixtures provide fresh environments and credentials, never a preconfigured app.
- Helpers may handle processes, terminal keys, transcript parsing, cleanup, and
  artifact collection. Do not bury an entire CUJ inside an opaque helper.
- Provider configuration journeys must complete a real TUI task. A startup banner,
  config file, echoed prompt, or tool output alone does not prove completion.
- Keep all CUJs as descriptive top-level `integration/test_*.py` files. Do not
  create a separate regressions category. Shared process/terminal/evidence helpers
  and Docker build files belong in `integration/utils/`; keep pytest entry points
  and run documentation at the suite root.
- Current scope is basic Claude/Codex configuration, routing, script usage,
  command forwarding, and configure/revert CUJs, plus Copilot CLI headless
  model tasks, one TUI model-switch journey, one MCP add, tool-call and revert journey,
  one OTLP trace-export journey and one managed-config journey turning off VS Code
  (blocking Linux and Windows lane), plus Antigravity CLI configure, TUI, headless, External Models,
  MCP-tool, skill-directory, and revert journeys (blocking Linux lane), plus VS Code Copilot Chat
  configure/revert and chat journeys driven through the real VS Code window: file tasks on a
  Databricks Claude model then a GPT model in one window, a Model Provider Service model, and new
  models after a reconfigure (blocking Linux lane; the Windows leg runs in the
  scheduled advisory workflow). The VS Code
  lane follows rules 1-12 with its window in place of a TUI: visible clicks and keys, no seeded
  settings or VS Code state, no driver extension or internal commands. Do not add other
  MCP/skills functionality,
  tracing, or the broad configure-option matrix without a new scope request.
  Existing `mcp --help` checks cover dispatch only.

- **Add:** state the user scenario and affected versions, choose the category,
  add a focused test and coverage row. Demonstrate regression failure on the
  affected combination when it is available.
- **Modify:** preserve or strengthen assertions. Explain a changed product
  contract rather than silently redefining success. Update both coverage READMEs
  and scenario/version inputs when their claims change.
- **Remove:** explain obsolete/duplicate coverage and where any still-required
  behavior is tested. Mark remaining gaps as not covered. Never remove a case
  merely because a real agent or gateway currently fails it.
- Help is not desktop startup; configuration is not a completed task; routing
  bypass is not successful routing; launcher-style arguments are not Isaac.

## Verification

```bash
uv run pytest tests/test_integration_contract.py
uv run ruff check tests/ scripts/run_integration.py
uv run ruff format --check tests/ scripts/run_integration.py
python3.12 scripts/run_integration.py --help
```

Run integration through `scripts/run_integration.py` with explicit versions.
Use `--installation-only` for package checks and `-- -k EXPRESSION` for a reported
subset. Live checks require the e2e workspace and bearer/profile. Model overrides
are optional inputs for reproducing an explicit-model failure.
Report passes, failures and what was not run. Collection/lint/package checks
are not evidence of a live integration pass.

## Diagnosing flaky tests

CI failures land in `main.eng_unity_ai_gateway.ug_cli_test_failures` (one row per
failed test, with `branch`, `ts`, `error` and `job_url`). Before changing a test:

- Group failures by error, branch and time. Failures that stop when a fix merges are
  fixed, and failures on one branch are usually that branch's bug.
- If every test in a file fails in the same run with a backend error, it is workspace
  state (for example a FAILED UC connection), not the test.
- Read the job's evidence artifact. Compare the agent's stdout with its transcript
  before blaming the prompt or the model.
