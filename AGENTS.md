# Agent Instructions

## Project

Unity Gateway (`ug`) is a Python CLI that configures and launches coding agents through a
Databricks workspace. Its internal Python package remains named `ucode` for backward compatibility.

The package code lives in `src/ucode/`.
Tests live in `tests/`.

## Commands

- Run the full test suite with `uv run pytest`.
- Run focused tests with `uv run pytest tests/<file>.py`.
- Tests under `tests/e2e_cuj`, `tests/integration`, and `tests/cloud_integration` exercise real
  behavior and never use pytest `monkeypatch`; `test_live_suites_do_not_use_pytest_monkeypatch` enforces this.
- Run e2e tests with `UCODE_TEST_WORKSPACE=<db_workspace_url> uv run pytest tests/test_e2e.py -v`.
- When you fix a failing test, add a new file to `tests/failure_log/` (format in its `README.md`; never add entries to a shared file or index) classifying it as a caught regression (the fix was in `src/`), a change detector (a correct change broke an implementation-coupled test and the fix was in the test) or a test bug (it failed with no product change). Do not write tests that only detect change or depend on their run: exact log or UI wording beyond what users rely on, call order of internal helpers, private data layout, collection-time randomness (`uuid4()`, timestamps) in test ids, or terminal-width-dependent output assertions.
- Run the lint gate (ruff check + ruff format check + ty) with `just lint`; `just fix` autofixes. These are the same checks CI's `Checks` job runs. Without `just` installed, use `uvx --from rust-just just lint`, or run the underlying `uv run ruff ...` / `uv run ty ...` commands directly.
- Run the CLI from the current checkout with `uv run ug ...`.
- Reinstall the local checkout as the Unity Gateway tool with `uv tool install --reinstall .`.

## Development

- Use Python 3.12+.
- Keep changes scoped to the requested behavior.
- Follow the existing module boundaries: CLI orchestration in `cli.py`, CLI-agent behavior in `agents/<name>.py`, desktop-app adapters in `agents/desktop/` with CLI setup/cleanup orchestration in `agents/desktop/setup.py`, shared agent dispatch in `agents/__init__.py`, Databricks calls in `databricks.py`, skill download (UC fetch client + on-disk writer + download orchestration) in `skills_download.py`, MCP-connection state glue in `mcp.py`, and presentation helpers in `ui.py`. Skill download persists no disk state — it writes files to `--path` (or the home dir) and registers only the schema-less skills MCP connection. `ug configure skills` with no `--location` (or `--mcp` with no `--location`) registers that schema-less connection without downloading anything.
- Prefer existing helpers for config file writes, state persistence, UI messages, and Databricks authentication.
- Always use `state_cli_profile(state)` from `ucode.custom_oauth` instead of `state.get("profile")` when resolving a Databricks CLI profile from saved state for token fetches, workspace API calls, or agent/helper launches, so custom OAuth launches do not fall back to a missing or stale generic default profile.
- Do not add local gateway proxies, relays, or forwarding listeners in front of AI Gateway unless no other option exists. They make ug much heavier, harder to debug and work with, and harder for customers to onboard. Prefer existing proxy-free mechanisms such as agent base URL and header configuration, hooks, launch-time route selection, and gateway-side features. If a proxy is unavoidable, explain in the PR why every proxy-free option fails and obtain explicit maintainer sign-off.
- Every always-on background process ug needs is a listener of ug's one per-user background service (`ucode/background_service.py`, `ug background-service`): register it with `background_service.enable(Listener(...))` (its path prefix on the service's one loopback port, and an entry point that builds its request server) and remove it with `background_service.disable(name)`. Never install another systemd unit, LaunchAgent or scheduled task; `tests/test_background_service.py` fails when code outside `background_service.py` drives a service manager.
- Use `ucode.os_compatibility.subprocess_cross_os.run` / `ucode.os_compatibility.subprocess_cross_os.popen` for subprocesses; they resolve Windows npm wrappers automatically and default text streams to UTF-8 with replacement for invalid bytes. Keep commands as argument lists. Do not repeat these encoding defaults at callsites; explicit encoding/error overrides and binary mode remain supported. Ruff rejects direct `subprocess.run` / `subprocess.Popen` calls outside `os_compatibility/subprocess_cross_os.py` and tests.
- Code that replaces ug's own installation (`ug upgrade`, any `uv tool install` of ug) runs on top of files the install deletes. Import, and load lazily cached data, before the install starts, never after: a module imported afterwards comes from the new release or is missing. rich loads its character-width table (`rich._unicode_data.unicode*`) on the first non-ASCII character it prints, so `upgrade_cmd` measures `✔` with `cell_len` before installing.
- Use `acquire_exclusive_file_lock` / `release_file_lock` from `ucode.os_compatibility.file_lock_cross_os` instead of calling `fcntl.flock`, `fcntl.lockf`, or `msvcrt.locking` directly. Ruff enforces this outside the compatibility module and tests.
- Use `is_admin`, `windows_program_files_dir`, `windows_program_data_dir`, and `windows_system32_dir` from `ucode.os_compatibility.system_cross_os` instead of calling `IsUserAnAdmin` or reading `ProgramFiles`/`ProgramData`/`SystemRoot` directly.
- Resolve a workspace URL from the user (`--workspace`, `UG_WORKSPACE`, a `--profile`'s host, the interactive picker) with `workspace.resolve_workspace` before using it as a `state.json` key or comparing it with saved state. It keeps the workspace id on a host that serves several workspaces and returns the key earlier versions saved on any other host. Build a key with `workspace_key` (or `state_workspace_key` from a loaded state) and split one with `split_workspace_key`; never concatenate `?w=` by hand.
- On a host that serves several workspaces, every request to it must carry the selected workspace:
  - ug's own HTTP clients merge `workspace_headers(url)` into their headers (it returns nothing for other hosts and single-workspace hosts).
  - A ug helper that an agent or an OS hook starts (`ug mcp-proxy`, `ug otel-*`, router and Cowork hooks, etc.) gets `*workspace_id_args(host)` on its argv, and its command takes a hidden `--workspace-id` and calls `workspace.pin(host, workspace_id)` before any request.
  - Agent configs and launch headers are built from the saved `workspace_id` (`selector_headers`).
  - Add a test beside `tests/test_workspace_selection.py::TestHelperArgv` for each new helper or client.
- Do not pass an `ssl` context or `verify=` to an HTTP client. `tls.apply()` selects the trust store (`UG_TLS_TRUST_STORE`, then `tls_trust_store` in `state.json`, default `os`) for the whole process; call it first in the `main()` of any new module started with `python -m`. Build a `network error:` reason for a failed request with `databricks._network_error_reason`, which adds the certificate hint, and give a `uv` child that installs packages `env=tls.uv_environment()`.
- Use `launcher.exec_or_spawn` when handing the terminal to an agent. Shell strings and explicit executable overrides keep their existing subprocess semantics.
- Every child process inherits `UG_HEADERS`, including an agent started from another agent's session. The gateway records `Databricks-Custom-Coding-Agent` ahead of `User-Agent`, so the root callback drops an inherited one when it launches an agent (bare `ug` or `_AGENT_LAUNCH_COMMANDS` in `cli.py`); helper subcommands such as `mcp-proxy` keep it, since they run under the agent their parent launched. Add a new agent command outside `TOOL_ALIASES` to `_AGENT_LAUNCH_COMMANDS`, or it reports the parent's agent.
- Add or update focused tests for behavior changes.
- Features affecting configuration, agent setup or launch, or managed/user files should work across all three `ug configure` modes and include tests covering bare `ug configure`, `ug configure --global`, and `ug configure --user` (see [tests/AGENTS.md](tests/AGENTS.md) for where unit vs. integration scope tests live):
  - bare `ug configure` writes both machine-wide and per-user settings (unless `UG_SKIP_OS_SETTINGS=1` or an installed published-config marker defers machine-wide writes to `--global`).
  - `ug configure --global` writes machine-wide settings only (no per-user agent settings; skips user-only agents and per-user MCP/skills/AI tools, rejects `--mcp`/`--enable-databricks-ai-tools` and `ug`/Python installs under a user home directory); subsequent unprivileged launches write per-user settings, and a workspace with a published agent configuration runs the managed-run rebuild path (`published_agent_config.py`).
  - `ug configure --user` skips OS-managed writes and elevation, saves `user` scope, and refuses conflicting agent-managed files. A workspace with a published managed configuration is applied best effort to user settings — the enabled agents' model choices plus per-user MCP servers and skills — skipping machine-wide-only keys such as admin native settings with a warning; with an installed published-config marker the machine-wide files already carry it.
  - Parametrize unit/component tests across bare, `--global`, and `--user` (see `tests/test_cli.py`), asserting each mode's expected behavior—or the documented skip/refusal where a feature is user-only under `--global`.
- Keep fixture/test replacements on the same `monkeypatch` undo stack; independent `patch` or manual environment restore can leak stale state. Use `isolated_databricks_bearer` for PAT-export tests. The root pytest plugin checks every environment key and newly leaked Mock attributes on `ucode` modules at fixture-scope boundaries and reports without repairing state; fix owning fixtures instead of exempting application names. Keep subprocess regressions for teardown ordering, including absent/empty/set environment baselines, and run format/contract validators for added test artifacts.
- In live agent tests, assert completed outcomes and correlated request/response semantics.
  Do not require an exact number or order of model, tool, subagent, or routing calls merely
  because a prompt requests it. Native recovery and agent planning can produce extra calls.
  Require relevant evidence and validate every matching call; use exact counts only when
  cardinality is the contract being tested, such as routing disabled or one selection per response.
- Never trigger a workflow with `pull_request_target`; `tests/test_integration_contract.py` rejects it. Use `pull_request` for checks that need no secrets. For checks that need secrets on fork PRs, use the default-branch `issue_comment` workflows. Only members/owners may request a run that executes PR code with CI secrets (as in `fork-integration.yml`), after reviewing the changes. Only members/owners may request `/ug-review`. On forks, run Open Code Review only. Polly has shell access and must skip fork heads before authentication.
- Request integration with a plain-text `/integration-test <sha>` comment containing the full 40-character reviewed head SHA, not a short hash or commit link. A push to any branch in a fork requires a fresh comment.
- Do not modify generated or lock files unless the dependency graph intentionally changes.

## Releasing

Releases are cut by the [Release workflow](.github/workflows/release.yml). It runs on a
schedule weekdays at 15:00 UTC (schedule only): it bumps the patch version of the newest
stable tag (0.2.3 → 0.2.4 → …), skipping itself when any `v*` tag — stable or pre-release
— already points at `main`'s head. A manual dispatch from `main` requires an explicit
version, including pre-releases (a tag such as `v0.2.2rc1` is created and the GitHub
Release is marked as a pre-release). The workflow runs the full CI gate, proves
the tag builds (`uv build --no-sources --build-constraint build-constraints.txt --require-hashes`,
`twine check --strict`, and wheel/sdist smoke tests; the build environment is hash-pinned by
`build-constraints.txt` — regenerate it when the build-system requirements in
`pyproject.toml` change; see the file's header), and only then tags `v<version>` and
creates the GitHub Release. If the GitHub-release job fails after tagging, use
"Re-run failed jobs" on the same run — re-dispatching would fail validation because
the tag already exists. If a manual release and the scheduled run collide, one queued
run may be dropped — check Actions and re-dispatch. The PyPI page text comes from
PYPI.md; keep its links absolute and leave README.md as the GitHub-facing readme.

Publishing to PyPI happens afterwards through the central
`databricks/secure-public-registry-releases-eng` pipeline (its `release-unity-gateway.yml`):
run it with ref `v<version>`, following its dry-run → TestPyPI → PyPI sequence — the
TestPyPI publish is automatic, the PyPI publish needs approval from the `pypi-unity-gateway`
environment reviewers, and release status posts in #ug-release. The central build must
fetch full git history and tags (uv-dynamic-versioning derives the version from tags) and
use the same build command as our Release workflow.

To pause the automatic schedule: Actions → Release → "…" → Disable workflow, or
`gh workflow disable release.yml`. Tags are immutable by ruleset, so a bad release is
never re-tagged or version-reused: yank the distribution on PyPI and cut a new patch
with a manual dispatch.

## CLI performance metrics

Use `from ucode import metrics` for instrumentation. The recorder and helpers live in
`src/ucode/metrics/__init__.py`; `metrics/exporter.py` aggregates observations with the
OTel SDK and uploads OTLP to `/api/2.0/ai-gateway/ug-cli/otel/v1/metrics` in a detached process.
Recording is enabled only by `UG_ENABLE_METRICS_EXPORT=1` and defaults off.
`interactive_wait` is true only when a user is waiting to give input.

- Keep `begin`/`finish` at the CLI lifecycle boundary and `start_agent`/`agent_handoff`
  around agent startup. The Typer callback uses `set_command()` to attribute observations
  to the parsed command. Individual operations must not create or replace the recorder.
- Call `metrics.bind(workspace, token)` where an operation obtains, reuses, or refreshes
  its workspace token. Reuse those credentials; never authenticate solely for telemetry.
  Use the selected workspace key, including its workspace selector. Observations recorded
  before the first binding belong to that first workspace; pass `workspace=` explicitly
  when an operation targets a different workspace.
- Use metric-name constants from `metrics`, such as
  `@metrics.timed(metrics.AGENT_CONFIGURATION_DURATION_MS)`, for a whole synchronous
  operation including its retries. The decorator binds existing `workspace`/`token`
  arguments and derives the error operation by removing `_duration_ms` from the name.
  For a smaller block, use `metrics.measure(metrics.DEPENDENCY_INSTALL_DURATION_MS,
  operation=metrics.DEPENDENCY_INSTALL_OPERATION, dependency=tool, action="install")`.
  `metrics.annotate(...)` adds labels discovered during that measurement; `metrics.record(...)`
  handles counters, byte sizes, or durations measured across callbacks. To attribute a
  measurement to an awaited operation's own duration — a timed caller that reuses a token
  another thread fetched untimed (the launch's speculative Databricks token fetch) reports
  that fetch once as the launch's cache miss — call `metrics.record_awaited_duration(name, ms)`
  inside the `measure` block, where `name` is the measured metric (it walks up to that scope). The value rides the measure scope outside the label set, so
  `record` can never export it as a sample attribute.
- Report handled errors with `metrics.failure(operation, error, ...)`; set
  `continued_with_fallback=True` when execution recovers. Use the existing `phase` label
  (`startup`, `command`, or `agent_session`) to distinguish errors. Preserve the original
  result or exception; telemetry must never rerun an operation or change its exit status.
- Define new metric-name constants in `metrics/__init__.py` and register them in
  `DURATION_METRICS` or `COUNTER_METRICS`; add labels to the typed
  label allowlists. String values must be bounded identifiers; never record tokens, URLs,
  prompts, response bodies, or raw exception messages. A new non-duration histogram also
  needs an entry in `METRICS` and its unit and bucket configuration in `exporter.py`.
- Keep OTel SDK imports and uploads in the exporter. A daemon starts the detached exporter
  when recording is enabled; command threads hand off observations through an unbuffered,
  nonblocking pipe. The exporter holds at most 1,000 observations and uploads every 60 seconds,
  on a flush signal, or after EOF when the CLI exits or execs an agent. Recording and shutdown
  must never wait for locks, process startup, pipe capacity, or networking. A bounded startup
  backlog handles helper startup; contention and backpressure may still drop telemetry.
- Test new instrumentation with the `metrics_recorder` fixture and the relevant operation
  tests. Run `tests/test_metrics.py`, `tests/test_metrics_isolation.py`, and `just lint` for
  recorder/exporter changes; preserve disabled-mode and stalled-export isolation coverage.

Startup instrumentation uses these constants (all in `metrics`):

| Constant | Where and how to use it |
| --- | --- |
| `UG_STARTUP_DURATION_MS` | Emitted by `agent_handoff()` or `finish()` from the entrypoint start time; includes user wait time and marks `interactive_wait`. Operation code must not emit another startup sample. |
| `UG_CONFIGURE_DURATION_MS` | Emitted by `finish()` for every `ug configure` run (bare, `--global`, `--user`, success or error) from the entrypoint start time, and uploaded only once a workspace is bound; includes user wait time and marks `interactive_login` and `interactive_wait`. Operation code must not emit another configure sample. |
| `CLI_IMPORT_DURATION_MS` | `record()` in the entrypoint around importing the selected CLI implementation. |
| `DEPENDENCY_SETUP_DURATION_MS` | `timed()` around the complete bootstrap dependency check, with `agent` and `cli_version_check_skipped`; prompts mark `interactive_wait`. |
| `DEPENDENCY_INSTALL_DURATION_MS` | `timed()` around one dependency installer, or `measure()` around an install/update/downgrade subprocess with `dependency` and `action`. |
| `DEPENDENCY_INSTALL_OPERATION` | The matching error operation for a dependency-install `measure()` block; the duration constant is derived from it. |
| `AGENT_CONFIGURATION_DURATION_MS` | `timed()` around `configure_tool()`, with the selected `agent`, `config_scope`, and `interactive_wait`; includes user wait time. |
| `SKILLS_REFRESH_DURATION_MS` | `measure()` around checks and updates for existing downloaded skills, after no-work returns; annotate `deadline_reached` after the bounded refresh. |
| `SKILLS_REFRESH_OPERATION` | `failure()` for a handled refresh error that lets launch continue; the duration constant is derived from it. |
| `COMMAND_OPERATION` | `failure()` in CLI exception handlers resolves this to the parsed command name and ignores cancellation and propagated agent exit codes. |
| `UG_CLI_ERROR` | Emitted by `failure()` with phase and sanitized error labels; call that helper rather than incrementing the counter directly. |


Authentication and API instrumentation uses these constants (all in `metrics`):

| Constant | Where and how to use it |
| --- | --- |
| `DATABRICKS_TOKEN_FETCH_DURATION_MS` | `timed()` around a token fetch, including refresh or login, with `token_source` (`environment`, `command`, `cli`, or `sdk`) and `in_process_cache_hit`; SDK imports happen before timing. |
| `DATABRICKS_TOKEN_FETCH_OPERATION` | The error operation for a token-fetch `measure()` block; the duration name is derived from it. |
| `DATABRICKS_LOGIN_DURATION_MS` | `timed()` or `measure()` around browser login, with `login_method` (`cli` or `sdk`); call `mark_login()` when login starts so startup samples include `interactive_login`. |
| `DATABRICKS_LOGIN_OPERATION` | The error operation for login measurements and `failure()` on a nonzero login-process exit; report the exit code without changing the caller's retry behavior. |
| `CODING_AGENT_CONFIG_FETCH_DURATION_MS` | `timed(reason_result=True, continued_with_fallback=True)` around fetching the workspace's managed coding-agent configuration. |
| `MODEL_SERVICE_DISCOVERY_DURATION_MS` | `timed(reason_result=True, continued_with_fallback=True)` around listing and classifying model services, with `cache_hit` for the in-process catalog cache. |
| `CLAUDE_GATEWAY_CATALOG_REFRESH_DURATION_MS` | `timed(reason_result=True, continued_with_fallback=True)` around the best-effort Claude gateway model cache refresh. |
| `MESSAGES_TRANSLATED_LISTING_DURATION_MS` | `timed(reason_result=True, continued_with_fallback=True)` around asking the gateway which models of an OpenAI or Azure OpenAI service it serves Claude Code, at discovery and launch, with `cache_hit` for the in-process listing cache. |
| `MODEL_SERVICE_ACCESS_CHECK_DURATION_MS` | `timed()` around the model-services access check, including all pages it reads. |
| `HTTP_REQUEST_DURATION_MS` | `record()` once per HTTP attempt, including failures, with `api_operation`, `http_method`, `attempt`, and `http_status_code` when a response exists; excludes retry backoff. |
| `HTTP_RETRY_COUNT` | `record(..., 1)` before each retry, with `api_operation` and `http_method`; never count the first attempt or count an outer retry twice. |

HTTP helpers annotate the enclosing operation with its final response status. Pass
`http_status_code=None` after a network failure with no response to clear an earlier
attempt's status. Use `http_attempt()` to number retries managed by an outer API helper;
`http_result` reports only the final failure at that boundary. Use
`http_failure_reported_by_caller()` when only the caller knows whether a fallback recovered a
failed request: `http_result` skips it, and the caller reports it with `failure()`.

Usage and routing instrumentation uses these constants (all in `metrics`):

| Constant | Where and how to use it |
| --- | --- |
| `UG_USAGE_DURATION_MS` | `timed()` around `usage_cmd()`, from Databricks CLI setup through workspace/token lookup, budget retrieval, and report rendering, with `show_all` reflecting `--all`. |
| `ROUTING_DECISION_DURATION_MS` | One sample per bounded routing call, published by its boundary once it settles: the time from the start of `select_route()` to its completion, including request construction, the HTTP request, response decoding, and selection validation, with `routing_trigger` set to `first_prompt` or `subagent` and `http_status_code` when a response is available. A call that never selected publishes no duration. An unbounded `select_route()` keeps its own `timed` sample. |
| `ROUTE_VALIDATION_DURATION_MS` | `timed(reason_result=True, continued_with_fallback=True)` around the startup and `/smart-router on` `routes:validate` calls, including the HTTP request and its 10 s deadline. A caller that opts into `retry_on_timeout` (Cowork's SessionStart hook, whose 60 s budget covers a second deadline) retries a timed-out attempt once inside the same measurement: both attempts are `http_attempt`-numbered, each probe is isolated from the measurement with `without_measurement` (only its workspace binding carries over), `HTTP_RETRY_COUNT` is recorded before the retry, and the final failure reports exactly once — transport errors at the `routes_validate` HTTP boundary, deadline and check failures as `route_validation`. A late real verdict from attempt 1 beats a double timeout; a definitive late HTTP answer is adopted as the verdict, an inconclusive transport failure is skipped. An HTTP 404 leaves routing on; any other failure, a missed deadline, or an unsupported list turns it off at startup and on `/smart-router on`. Choosing Codex Auto after a failed check turns routing on while a background rerun decides. Its HTTP attempt uses `api_operation="routes_validate"`. |

All three durations are recorded on success and failure. Use `subagent_routing()` around
subagent route selection so its trigger is scoped to that decision. Each routing HTTP
attempt also uses `HTTP_REQUEST_DURATION_MS` with `api_operation="routes_select"`,
`http_method="POST"`, `attempt=1`, `2`, or `3`, and `http_status_code` when a response is
available. Each retry also records `HTTP_RETRY_COUNT` with `api_operation="routes_select"`
and `http_method="POST"` before the next attempt.

Proxy instrumentation uses these constants (all in `metrics`):

| Constant | Where and how to use it |
| --- | --- |
| `PROXY_REQUEST_DURATION_MS` | `record()` once when the proxy handler finishes forwarding or stops on an error/disconnect, measured from handler entry and including body reads, token lookup, the auth retry, and response streaming; label `client_disconnected`. |
| `PROXY_UPSTREAM_HEADERS_DURATION_MS` | `record()` when each upstream response's headers arrive, measured from the start of forwarding, with `attempt=1` or `2`; the second sample includes the first attempt and token refresh. |
| `PROXY_FIRST_BYTE_DURATION_MS` | `record()` on the first nonempty chunk of the response selected for forwarding, measured from the start of forwarding before writing that chunk; includes an auth retry and is absent for empty responses. |
| `PROXY_RESPONSE_BYTES` | `record()` once per handled request with the response body bytes written and flushed to the client, including partial responses; excludes headers and the rejected auth response consumed before retry. |
| `PROXY_AUTH_RETRY_COUNT` | `record(..., 1)` immediately before retrying after an upstream 401/403; do not count the initial attempt. |
| `PROXY_REQUEST_OPERATION` | `failure()` once for a terminal proxy failure with `phase="agent_session"`; a recovered auth rejection or ordinary client disconnect does not emit an error. |

Proxy observations use `workspace=metrics_workspace` and labels `proxy_mode`
(`gateway_auth`, `relay`, `codex_runtime`, or `otel`), `api_operation`, and `http_method`, plus
`http_status_code` once upstream headers arrive. Reuse the proxy's existing token
with `metrics.bind()`; never fetch credentials solely for metrics. Duration names
are registered in `DURATION_METRICS`, the retry counter in `COUNTER_METRICS`, and
`PROXY_RESPONSE_BYTES` in `METRICS` with byte units and `BYTE_BOUNDS` in the exporter.

## Smart-routing configuration

`SMART_ROUTER_CONFIG_VERSION` is the external selector. Version definitions live in
`src/ucode/smart_routing/config.py` under `_VERSIONS`; their managed environment keys
are registered in `SMART_ROUTING_ENV_KEYS` in `src/ucode/constants.py`.
An unset or empty selector preserves legacy environment-flag behavior.
A valid nonempty selector overrides every conflicting legacy value in that registry.
Do not use `setdefault` or preserve inherited values for version-owned parameters.
Resolve and materialize valid selectors at the CLI boundary before argument parsing or callbacks.
The three retired compact names in `_REVISION_ALIASES` remain known selectors. They resolve to
v3 even on plain launches so existing pins keep working. See "Adding a config type or revision".
Unknown selectors are a no-op: do not apply a preset, mutate the inherited environment, or raise
an error. Existing legacy flags and explicit launch/session controls retain their behavior.
Restore the inherited environment on every exit.
`--disable-smart-routing` and session on/off controls still apply after version expansion.
`--enable-smart-routing` and managed smart routing turn routing on only through
`apply_enabled_version` in `config.py`: keep a known version, otherwise select
`DEFAULT_ENABLED_VERSION` (`subagent_orch_v0_router_policies_v3`; an unknown selector is replaced for that launch). Neither may rewrite
already-resolved version flags.

Every new `smart_routing` or `smart_router` routing-control environment variable must be registered in
`SMART_ROUTING_ENV_KEYS` in the same change, including orchestration controls.
`SMART_ROUTER_USAGE_BASE_URL` is launch-only and stays out of it. Every current and future smart-router
usage variant (Claude Code `register.ts`, Claude Desktop `cowork_routing.py`, Codex `codex_smart_router.py`)
must receive it. When it starts with `https://`, for example
`https://smart-router-savings-1965859176160743.aws.databricksapps.com`, usage keeps its normal output and adds
`Full session breakdown (updates within 5m): <base>/sessions/<session-id>` just above the requests table, or at the end without one (trailing slashes removed). Any other
value changes nothing. Python variants use `savings.with_usage_link`; Claude Code puts a `Link` in its pane.
Pass Claude's resolved launch baseline through native `pluginConfigs` options in the existing
launch settings. Keep the TypeScript static; toggles must not write configuration files. An explicit toggle
may delegate the session-control write to UG's CLI, which validates and replaces that file
atomically; the mod itself still writes no file.
Outside Auto, native `/smart-router off` remembers the accepted OFF choice in Claude's
plugin store by native conversation ID. Relaunching that conversation restores its controls
without collecting feedback again; `/smart-router on` removes the saved OFF choice.
New conversations retain their launch default. Startup and validation results must not
be saved as explicit choices, and Auto continues to derive routing from its selected model.

Codex Auto is enabled by `subagent_auto_v0` or `subagent_auto_savings_v0`. Its native `/model` Auto row
opens a main-model selector through the session interposer. Keep the row and model changes
launch-only; never send the synthetic row ID to inference or save it as a default.
Manual model selection turns session routing off through the existing feedback control.

Claude Auto is enabled by `subagent_auto_v0`, `subagent_auto_savings_v0`, the legacy
`subagent_auto_v0_claude_only`, or `subagent_auto_savings_v0_claude_only`. The Claude-only
versions leave Codex routing off. Savings accounting is enabled by default in supported routed sessions.
`ENABLE_SMART_ROUTER_AUTO_MODE` is an internal derived flag: that version sets it to
`"1"` for Claude, and the shared Auto versions also set it for Codex. Other versions set
it to `"0"`. Setting the flag directly,
managed smart routing alone, and an installed static Auto row cannot enable Auto.
Capture the selected version in a scoped Python context before materializing its
flags and consuming the environment selector. Restore that context on every exit;
do not leave the selector in child environments, where it could reapply a preset
over a session's routing overrides. Only an eligible exact-version launch supplies
`autoPicker` to the native mod. Routing off, first-prompt routing and print mode
never enter Auto.
Fresh Auto launches use the managed default model, or the first available model;
explicit model arguments and native resume retain precedence over startup Auto.
Fresh Auto session controls start OFF; native startup initializes the selected state
without treating a manual-model launch as a feedback-gated user disable. Ordinary
launches preserve installed Auto picker metadata without enabling the feature.
Explicit configure removes UG Auto aliases and picker metadata unless the exact Auto
version is selected and routing remains enabled. Revert removes them after restoring
backups, including aliases that a restored backup reintroduces. Cleanup respects user,
global, skip-OS and published-managed scopes, leaves foreign settings untouched, and
resolves a native saved Auto model to its allowed real target before removing its mapping.
An alias-only allowlist remains restrictive; unresolved targets fail before cleanup writes.
Revert retains captured alias targets in the existing UG state until cleanup succeeds, so
a failed native write can retry after source mappings were restored away. Live mappings
override retained targets; the final restored policy still determines allowed targets.
Ordinary launches and session toggles do not perform this cleanup.
Configure provisions Auto aliases only with the exact Auto version and effective routing
enabled. For a UG-owned picker
without managed smart routing, it sets `modelPicker.replaceBuiltInOptions=false`.
When managed Claude `smart_routing_enabled` is true AND the configure-time selector
is `SMART_ROUTER_CONFIG_VERSION=subagent_auto_v0`, `subagent_auto_savings_v0`, the legacy
`subagent_auto_v0_claude_only`, or `subagent_auto_savings_v0_claude_only`,
configure keeps `replaceBuiltInOptions=true` on the UG-owned static catalog and serves
Auto from one row inside it, first among UG's rows (below Claude's native Default row): the default variant's alias with label `Auto`, its
`modelOverrides` mapping, and (when an admin sets `availableModels`) both aliases and targets in `availableModels`. That mode
is written at configure only — launches preserve whichever installed mode the file
carries, and a launch's own version selection never installs or converts the catalog.
In that mode native always stays on the static row's alias (the launch passes it as
`staticModel` and starts on it), so `/model` checks Auto for every main model; the mod
holds the chosen main model in memory and its `$.store` preference and resolves the
real target from it. Main-model switches never run native `/model`.
Entering static Auto compares the held main model with the current model for cache warnings,
not the static alias's default target. Keeping the same main model skips the native warning.
Saving a different main model while Auto is active asks for confirmation before changing
the saved preference when the session has context. Cancellation keeps the current
main model and reopens the chooser. This check includes cold contexts and does not claim
that a warm cache exists. Other hooks' blocks and explicit confirmation requests still apply.
The main-model chooser opens only after the person confirms the Auto row in `/model` and
the picker closes, or on `/model auto`; never when `/model` opens, on a non-Auto pick, or
on Esc. The chooser presents every allowed main model in one scrollable list with the
current model first. The chooser names the current model and explains that subagents will be smart routed.
Native displays `Auto mode: Subagents smart routed.` before the chooser opens. Saving updates the prompt hint row's
`Auto (<main model>)` without writing a confirmation to the transcript. Native `/effort`
continues to work independently. A fresh launch
without a launch-only model starts on the stored main model; a per-model alias selected
natively (an earlier version's saved selection) still counts as Auto with that model.
Native context window and effort follow the static row (the default variant) for every
main model; the mod's prompt hint row names the held main model, not the row's alias.
The config version controls Auto activation; installed picker metadata does not. Configure
preserves foreign admin
picker/custom option settings. Claude owns model-specific effort capabilities and defaults.
Claude Auto configures immutable per-main-model aliases in `modelOverrides` and
permits only aliases whose real targets are allowed. Configure removes stale UG
aliases and sets `modelPicker.replaceBuiltInOptions` false only for UG-owned
pickers so the native custom option is visible. Preserve admin custom model options
and replacement pickers; skip Auto when they occupy or hide its native custom slot.
Personal configure does not discover or persist a picker for Auto; unrestricted
personal launches and foreign non-replacing pickers build Auto aliases in launch-only
settings when managed settings define neither `modelOverrides` nor `availableModels`.
Managed denials still filter aliases and their real targets. Only the launcher/mod sets `ANTHROPIC_CUSTOM_MODEL_OPTION` and
its display companions in the process environment: putting these in settings env
would reset the pointer whenever native `/model` saves a selection. Keep one Auto
row; aliases must not be separate modelPicker rows. Preserve other overrides and
regular picker rows. `/model auto` selects Auto and opens its main-model selector.
Keep `/auto` hidden as an internal selector command. Native context,
effort, inference target and indicator derive from the selected alias, never another
session's saved preference. The mod stores the per-workspace preference with native
`$.store` and never writes configuration files. An ordinary `/model` selection
disables session routing. Managed configuration changes require explicit configure;
a launch never installs or rewrites machine-wide configuration.

### Adding a parameter

An improvement changes the revision `DEFAULT_ENABLED_VERSION` points at, in the same PR; do
not add a new revision for it. Delete any opt-in revision the change makes redundant. Other
revisions keep their behavior. A new non-default revision is only for a named experiment
being measured; its PR must state what measurement would fold it into the default or retire it.

1. Define its environment-variable constant in `src/ucode/constants.py` and add it to
   `SMART_ROUTING_ENV_KEYS`.
2. Set an explicit value for it in **every** `_VERSIONS` entry, including existing versions.
   Choose values that preserve existing versions' behavior. Current parameters accept only
   the strings `"0"` and `"1"`; do not use booleans, empty strings, or omitted keys.
3. Add its consumer in the appropriate routing module. Use `resolve_environment` for
   config-aware reads, or the legacy flags materialized by `apply_config` at launch.
   Keep launch-scoped changes restorable and preserve legacy behavior without a selector.
4. `SMART_ROUTING_ENV_KEYS` controls environment snapshots, restoration, and launch/session
   off overrides. Keep routing activation limited to the V2 and subagent-only flags:
   orchestration alone must not enable routing. Add regression tests for the new parameter's
   controls. Session overrides must apply after version resolution.
   Update the native Claude mod's literal setters and registry coverage test in the same change.

`SMART_ROUTING_CONFIG_KEYS` extends the key set with revision-scoped flags that version
tables, session overrides, restoration, and the native mod's setters must carry, while the
routing-off wholesale clear keeps writing exactly the session-visible `SMART_ROUTING_ENV_KEYS`.

The retired attachment-context flag is not a preset or session-control key. An inherited
off value remains a process privacy opt-out; do not overwrite it when expanding a preset.
Attachment payloads follow the selected revision, and Cowork uses its saved revision. Cowork keeps its opt-out in `~/.ucode/cowork-attachment-opt-out.json`, which a routing-off configure
keeps and `ug revert` removes; an exported true value clears it, and `ug cowork-smart-routing
status` reports it. A launch
with no selector keeps the legacy opt-in (flag true, routing on), like routed effort.
Unreadable session controls send no payload.

`_validate_versions` runs at module import and rejects missing keys, unknown keys, and
invalid values. Do not weaken the complete-key check or infer required keys from `_VERSIONS`.
If a new parameter needs nonbinary values, add parameter-specific validation and tests.

### Adding a config type or revision

1. Add a complete mapping to `_VERSIONS` with an explicit suffix, such as `new_mode_v0`.
   An improvement never gets a new revision: it changes the default revision in place (see
   "Adding a parameter"). The next line applies only to non-default modes.
   For a changed existing mode, add `existing_mode_v1` rather than changing its `_v0` behavior.
   Do not add unsuffixed names or version aliases, except that a revision folded into
   the default keeps its retired name as an alias of the default in `_REVISION_ALIASES`,
   so pinned launches get the default instead of an unknown-selector no-op.
2. Define every key in `SMART_ROUTING_ENV_KEYS`; never rely on the caller's
   inherited environment to fill missing values.
3. Update the version table and examples in `README.md` and any affected bundled-skill docs.
4. Extend `tests/test_smart_routing_config.py` for the new mode, precedence over legacy flags,
   environment restoration, validation failures, and applicable session/launch behavior.
   Update unknown-version tests when a previously rejected version becomes supported.
   Follow `tests/AGENTS.md` and update its coverage READMEs.

Run `uv run pytest tests/test_smart_routing_config.py` plus relevant routing/CLI tests,
then `just lint`. These component checks do not establish live agent or gateway coverage.

## Style

- Keep user-facing CLI errors actionable.
- Use warnings for recoverable setup problems and errors for launch/runtime blockers.
- Preserve existing Rich UI conventions, including `print_warning`, `print_err`, `print_success`, `print_section`, and `spinner`.
- Avoid broad refactors while fixing a narrow bug.

## Live sessions and config file edits

When changing how `ug` creates, edits, or removes agent config files, plugins, skills, or binaries,
consider the effect on already-running agent sessions. Agents may re-read, watch, hot-reload, or
concurrently write those files mid-session (for example, Codex re-validates `requirements.toml`
provider settings on each turn and blocks open chats if they change, and Claude Code hot-reloads
settings/MCPs and writes `~/.claude.json` concurrently). Keep volatile or version-stamped values
out of files that running sessions strictly validate, preserve atomic writes and coupled-file
ordering, and keep `ug configure --preserve-sessions` aligned when adding or changing disruptive
writers.

## Fields `ug` manages

This is the allow list of fields `ug` owns. Every field not listed is left
alone. For each listed field, `ug` does one of:

- **Create/replace**: `ug` owns the whole value and writes it.
- **Merge**: `ug` writes only its own entries within a shared value and leaves the rest alone.
- **Ignore**: `ug` does not touch the field.
- **Launch-only (-c), never written**: `ug` overrides the value for that session without changing the saved file.

The two columns show what `ug` does without and with a [managed config](https://docs.databricks.com/aws/en/ai-gateway/coding-agent-configure-govern), the coding agent config admins publish through the API.

This is the intended behavior; we are still working to make the code match it in every case. In particular, `ug` today also clears some fields that this list leaves alone: the `env.ANTHROPIC_DEFAULT_*_MODEL_NAME` companions, `env.CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY`, `env.CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS`, and Codex `model_reasoning_effort`.

<details>
<summary>Claude Code</summary>

Fields live in `~/.claude/ucode-settings.json` and the OS-managed settings file (`/etc/claude-code/managed-settings.json` on Linux, `/Library/Application Support/ClaudeCode/managed-settings.json` on macOS, `C:\Program Files\ClaudeCode\managed-settings.json` on Windows), which takes precedence.

| Field | Without managed config | With managed config | Notes |
|-------|------------------------|---------------------|-------|
| `apiKeyHelper` | Create/replace | Create/replace | Gateway auth-token helper |
| `env.ANTHROPIC_BASE_URL` | Create/replace | Create/replace | Gateway endpoint URL |
| `env.ANTHROPIC_CUSTOM_HEADERS` | Merge | Merge | Merge `ug`'s routing and attribution headers by name; other header lines left alone. Admin headers added under managed config. On a host that serves several workspaces, `X-Databricks-Org-Id` and `X-Databricks-Workspace-Id` are added last, so an admin header can't change the workspace |
| `env.CLAUDE_CODE_API_KEY_HELPER_TTL_MS` | Create/replace | Create/replace | Auth-helper cache TTL |
| `env.ENABLE_PROMPT_CACHING_1H` | Create/replace | Create/replace | Prompt-caching flag |
| `env.ENABLE_TOOL_SEARCH` | Create/replace | Create/replace | Tool-search flag |
| `env.CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES`, `env.UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL` | Launch-only | Launch-only | The `subagent_orch_v0_router_policies_v3` Claude preset disables summaries; routed CLI launch settings carry the flag and private marker, which restores the user's prior setting for nested agents. Other revisions and Cowork are unchanged. |
| `env.ANTHROPIC_AUTH_TOKEN`, `env.ANTHROPIC_API_KEY` | Create/replace | Create/replace | Blanked (`""`) so a shell credential can't outrank `apiKeyHelper` or the subscription login (Claude Code ranks both variables above them); a settings `env` value beats the shell's for the Claude process only. Always in `ucode-settings.json`, relayed launches included. Like the header mod, `ug configure` writes them to the managed file, and a plain launch never adds them, so another writer of the file that drops them isn't fought on every launch; present ones are left as they are. Admin `agent_native_settings` can't set them |
| `env.CLAUDE_CODE_USE_GATEWAY` | Create/replace | Create/replace | Gateway-routing flag |
| `env.ANTHROPIC_MODEL` | Ignore | Create/replace | The config's `default_model`, written by `ug configure` and identically by a plain launch (launch never changes it). A budget recommendation that differs, `--model`, or a forwarded `-- --model` reaches only that session through Claude Code's native `--model` flag, which outranks a managed `ANTHROPIC_MODEL`; no file is written |
| `env.ANTHROPIC_DEFAULT_*_MODEL` | Create/replace | Create/replace | Per-family default (opus, sonnet, haiku, fable); the config's family default wins under managed config. Without a managed config, left as the OS-managed file has them (model discovery skipped) when that file has a `modelPicker` with family defaults |
| `cache/gateway-models.json` in `CLAUDE_CONFIG_DIR` (default `~/.claude`) | Create/replace | Create/replace | Discovery-enabled launches atomically refresh Claude's native transient model cache with the selected source before startup; the paginated fetch has a two-second total deadline and no retries, and routed launches reuse its catalog. A failed or incomplete catalog fetch leaves the old file intact, warns, and launches (discovery-based smart routing falls back; Claude's own startup discovery still refreshes it); malformed entries are skipped; a failed cache write blocks launch. Revert leaves this shared native cache alone, like Claude's own cache; it is not a persisted UG configuration or policy |
| Model picker | Ignore | Create/replace | `modelPicker`; only for a managed static model list (`availableModels` and `enforceAvailableModels` are not written by default and may be set via admin native settings). A static list naming a model service whose primary destination is a subscription-relay MPS makes Claude Code CLI launch relayed for a user already signed in to a Claude subscription (credential swap, no `apiKeyHelper`; others keep gateway auth with a sign-in note) with the list still owning the picker; Claude Desktop keeps gateway auth for it (CLI-only for now) |
| `modelSettings.<Auto alias>.autoCompactWindow` | Launch-only | Launch-only | For an Auto alias without a native profile, uses the catalog input limit up to 1M tokens, or 200k when the limit is unknown. A known limit below Claude’s 100k minimum is left to Claude. Explicit window settings take precedence. |
| UG Auto metadata and saved selection | Merge | Merge | Explicit configure outside eligible Auto and revert remove UG-reserved aliases from `modelOverrides`, `availableModels`, and picker rows, plus an Auto custom-model environment triplet. Saved Auto `model` and Anthropic model environment values resolve to permitted real targets or are removed. Cleanup also covers native `settings.json` within the command's scope; unrelated models, aliases and policy remain unchanged. Launches and toggles do not clean these fields |
| `permissions.deny` | Merge | Merge | Add `ug`'s own `WebSearch` rule when it replaces web search; other rules left alone. `UG_CLAUDE_SERVER_SIDE_WEB_SEARCH=1` makes one launch strip the bare rule and hide `web_search` in its inline `--settings`; a managed, drop-in or user `WebSearch` deny makes it keep ug's MCP. The managed file never gets the deny; `ug configure --enable-server-side-web-search` (saved as `claude_server_side_web_search`) makes an explicit configure remove an existing bare one unless the admin's settings request it |
| Tracing | Ignore | Create/replace | The seven `CLAUDE_CODE_*`/`OTEL_*` trace keys and `otelHeadersHelper`; only when the config enables tracing |
| `managedMcpServers` | Ignore | Merge | Add/update the config's MCP server entries for a published MDM policy or explicit `--global` configure; other entries left alone. Regular user configure and launch register Claude MCPs in user scope because an unmarked machine file does not make these entries visible to Claude |
| Smart-routing hooks | Merge | Merge | `PreToolUse`, `PostToolUse`, `SessionStart`, `SubagentStart`; only `ug`'s own marked handlers, other hooks left alone |
| Admin `agent_native_settings` | Ignore | Create/replace | Managed file only; copied as-is. Keys `ug` owns are skipped, `permissions.deny` and hooks are merged, and `ug`'s MCP servers are added to an admin `allowedMcpServers`. Removed when the admin drops them, unless edited by hand |
| Smart Router Orchestrator hooks | Merge | Merge | Launch-only `UserPromptSubmit` and compact/resume `SessionStart` handlers, plus a Claude `SessionEnd` handler — registered for every routed session, since it also removes the mod-route dedupe markers routing writes with the feature off — that removes the session's orchestrator state files (recorded task, picks, delegation marker, root-model record, spawn history, and mod-route markers), for smart-routed sessions with `ENABLE_SMART_ROUTER_ORCHESTRATOR=1`; read the same session controls as routing. Claude also registers ug-managed `SubagentStop` and `PostToolUse` handlers (matcher `Agent|Task|TaskOutput|SendMessage` for `PostToolUse`), leaving user hooks intact: `SubagentStop` records an acceptance receipt per finished `ug-smart-router:*` helper (its successful Edit/Write/NotebookEdit targets from the transcript tail, no git or repository scan), and the root receives it ahead of the standing context on the next helper-completion result or prompt, then the receipt file is removed; `SessionEnd` also removes undelivered receipts. Evidence and context that cannot share Claude's 10,000-character cap are sent separately. A standing context that alone exceeds that cap keeps everything but the skill body, which becomes a pointer to the skill (the install-path entrypoint for the CLI, the plugin's `ug:orchestrator-workflow` copy for Cowork, which stays out of the slash menu, loads only when pointed to, and the host-side hook rewrites when it no longer matches the installed skill; a missing copy is written for the next session, and this one keeps the full context), and logs an ERROR each time that pointer is delivered: on every Cowork prompt and compaction, and on a CLI hook run only when it sends the full context rather than a reminder. Codex has no receipts and keeps its own acceptance guidance. Claude's prompt handler sends a one-line reminder when the active branch already has the context since compaction. Resume records a fresh session-scoped epoch; the first prompt delivers the full context even when rewind discards SessionStart output, then later prompts use reminders |
| `parentSettingsBehavior` | Create/replace | Create/replace | Managed file only: `"merge"`, so Claude Desktop layers its own policy for Cowork and Chat under this file instead of dropping it (and stops warning about it). Like the header mod, only `ug configure` adds it and a plain launch never does; an administrator's own value is kept. Revert removes it |
| Header mod | Merge | Merge | Managed file only, Linux, macOS, and Windows: `extraKnownMarketplaces.ucode-managed`, `enabledPlugins["ug-headers@ucode-managed"]`, and `ug-headers@ucode-managed` first in `prependPlugins` (an unset list becomes the mod plus `sec-default@builtin`). The mod's files live in an administrator-only `ucode-plugins` folder beside the managed file and add `UG_HEADERS` to each request. Installed, upgraded, and enabled only by `ug configure` (a terminal, or in place over an existing managed file through `sudo -n`; on Windows, elevated), never by a launch (even with `UG_HEADERS`, which instead warns when no header mod is enabled: neither ug's, current, nor another tool's enabled `ug-headers@` plugin such as Isaac's), so a launch writes no machine-wide files and another writer of the file that drops them isn't fought on every launch. The entries are written only once the files are in place; revert removes both, keeping `sec-default@builtin` when an admin has extended the list |
| Recipe mod | Merge | Merge | Managed file only, Linux, macOS, and Windows: `enabledPlugins["ug-smart-router-recipe@ucode-managed"]` and that mod last in `appendPlugins`, after user model rewrites. The mod's files ship in the header mod's `ucode-plugins` marketplace folder, and it alone writes the smart-router recipe into `CLAUDE_CODE_EXTRA_BODY`: the session mod never touches that variable, which Claude 2.1.331's guard denies to the user tier, so a machine without this mod simply sends no recipe. It owns the root `default_model` field the same way — a ug-launched session sends `default_model`, its configured default model (see docs/claude-mod.md), when the marker is non-empty; it never removes a caller's `default_model`, and other fields and sessions ug did not launch stay untouched. It also tags ug's `User-Agent` in `ANTHROPIC_CUSTOM_HEADERS` with `claude-code/<version>` and the `cli` or `sdk-cli` entrypoint before the platform suffix using `session.start` interactivity, and reapplies it on each turn; admin UAs and sessions with no valid version or known interactivity remain unchanged. It re-reads routing flags on each turn, so toggles reach the next request. Installed and enabled by `ug configure` like the header mod, and by a managed run, which enables only this mod (not per-launch `UG_HEADERS`) last in `appendPlugins` while keeping the administrator's entries; revert removes its entries with the header mod's |

</details>

A managed run is `ug configure --global` on a workspace that publishes an agent configuration.
It doesn't follow the tables above. It runs as root and rebuilds each supported agent's
machine-wide files from scratch. It reads the agent configuration and the agent's ownership table
in `src/ucode/ownership/<agent>.toml`, and the code lives in `published_agent_config.py`. To
support another agent, add its ownership table, its file builder in `published_agent_config.py`,
and its tests.

- When a change makes ug write, strip, or reserve an agent key, update the matching table entry.
  Then run `uv run python -m ucode.ownership --write docs/admin-managed-settings-reference.md`.
  Otherwise `tests/test_ownership.py` fails. Also update the corresponding documentation on the
  external docs website (`docs.databricks.com`).
- The run leaves the marker file `/etc/unitygateway/agents-state.json` (or `%ProgramData%\UnityGateway\agents-state.json` on Windows). While the marker file
 exists (`managed_files.published_agent_config_used()`), every other run skips the machine-wide
 files, as `UG_SKIP_OS_SETTINGS` does, and reads the agent configuration that the managed run
 saved.
- A managed run also installs and enables the recipe mod (never the header mod: a managed run
  doesn't support per-launch headers), so the smart-router recipe reaches the gateway from the
  policy tier on Claude releases that seat the guard.
- Without the marker file, a workspace with no agent configuration makes `--global` merge as the
  tables describe.

Claude Desktop third-party profiles live under `Claude-3p/configLibrary` in
`~/Library/Application Support` on macOS, `%LOCALAPPDATA%` on current Windows releases,
and `~/.config` on Linux. Windows can initialize the directory before first launch when Claude's registered MSIX package and executable are present. Linux requires Desktop to have opened once.
UG reserves UUID `5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6` for its generated profile.
Configure refreshes UG-owned connection, authentication, workspace, model, MCP, and tracing
fields, updates the metadata entry, and selects it. It retains these local preferences on repeat
configure for the same workspace identity: `coworkEgressAllowedHosts`, `allowedWorkspaceFolders`,
`disabledBuiltinTools`, `builtinBrowserAllowedDomains`, and `egressProxyUrl`. Workspace identity
includes the gateway URL and workspace selector headers. On workspace or selector changes,
network preferences (`coworkEgressAllowedHosts`, `builtinBrowserAllowedDomains`, and
`egressProxyUrl`) are reset; folder and disabled-tool choices remain. An empty egress-host list
remains empty. Malformed preference values are skipped with a warning so configure can continue.
Other profile fields, including unknown and legacy workspace-specific fields, are dropped.
Same-workspace connectors are retained until MCP reconciliation succeeds; changing workspaces
drops them. Revert deletes that file and entry.
The generated profile enables the manual import wizard with `claudeAiImport.enabled: true`.
Unrelated profiles and metadata are preserved. Only the previous selection is saved
in `~/.ucode/claude-desktop.json`; profile contents are not restored on revert.
Old random-ID and workspace-derived profiles are left untouched.
Desktop setup is configure-only and best-effort. Writes retain atomic replacement,
failure rollback, and the Desktop-only five-second lock timeout.
Desktop preserves recognizable hosted Claude model names so the native harness can select model
metadata and context limits. Non-Claude `system.ai.*` IDs and custom UC service FQNs outside
provider catalogs use `anthropic-aigw-<numeric catalog>.<numeric schema>.<numeric name>`.
Encode each UTF-8 byte as three decimal digits, keeping dots. Custom services migrate only
when workspace or schema discovery advertises an alias, or the supplied ID is already aliased;
otherwise retain their previous raw IDs. With support, raw/legacy Desktop `name` fields
change to numeric IDs while `labelOverride` remains the full FQN. A schema source can check the workspace catalog for
capability without adding those models to its list. Keep full decoded custom FQNs as labels,
including literal brackets. Provider targets remain unchanged. Canonical, legacy and numeric
custom inputs normalize to the same numeric ID. The numeric payload pattern is reserved.
Reuse Claude Code's GPT `[1m]` helper only for the hosted models before encoding, excluding
GPT-OSS. Keep context hints outside the numeric payload so the harness can read them. Hosted
GPT entries carrying this hint also set `prefer1m: true` in profiles and MDM policy to show
only the 1M option in Desktop. Existing Claude and provider metadata stay unchanged.
Static allowlists preserve their model selection, order, and duplicates; configuration does
not add catalog models to an allowlist. Deploy the backend's dual-format decoder before
upgrading the client; no alias-version header or advertisement flag is used. Shared discovery
and Claude Code lists keep their existing IDs. `modelDiscoveryEnabled` remains false;
live model discovery is separate follow-up work.
Custom UC services outside `system.ai` display their full decoded entity names in
`labelOverride`; provider and system models retain readable catalog or fallback labels.
Databricks-hosted `system.ai` Claude IDs and External Models targets that name a Claude
model also write `behavesAs` with that Claude model ID, taken from the ID rather than the
label, so Desktop resolves effort levels; custom model services and targets that don't
name a Claude model (for example Foundry deployment names) get none.
When `claude_otel_tracing` is enabled, Desktop's reserved profile also owns
`otlpEndpoint`, `otlpProtocol`, `otlpHeadersHelper`, and `otlpTracesEnabled`. A generated
`.sh`/`.cmd` wrapper pins the configuring Python installation, workspace, and profile
for the existing `otel-headers` command. Native sessions rerun it as tokens rotate;
no bearer is persisted. Disable/revert removes the wrapper, with atomic writes and
rollback shared with the profile. Disabled tracing omits these fields on replacement.
The reserved Desktop profile enables `toolSearchEnabled` and declares Claude-targeted
MCP servers in `managedMcpServers`, using the existing stdio proxy commands. Connector sync
requires a profile for the same workspace, replaces the connector list, and restores the
previous profile if plugin setup fails. It works before Cowork has started.
After a successful plugin update, legacy-plugin removal failures warn and keep the
updated plugin and native connectors; reconfigure retries the cleanup.
Claude setup also installs a generated Cowork plugin containing the current workspace's
managed and user-downloaded home-level skills, connector guidance, and hooks. It contains
no MCP declarations; reconfigure removes legacy plugin MCP files.
`ug cowork-smart-routing on|off|status` controls an explicit per-workspace
`cowork_smart_routing_enabled` preference for routing and orchestration together. Without
an override, Cowork inherits Claude's `smart_routing.enabled` from the saved managed config;
without that policy it is off. Plugin generation, hooks and status share this resolution,
and managed defaults are not persisted as explicit preferences. Enabled
user plugins include the shared orchestration role agents, routing config with no bearer
token, SessionStart validation, UserPromptSubmit context, and a native stream/spawn module.
The module labels recorded activity with the selected model and task under server review;
it preserves every other reviewed argument. Native spawning retains role instructions.
Routing uses the validated Desktop profile inventory and preserves other specialized/resumed agents.
Hook failures retain normal delegation; hooks check the saved preference before making requests.
The runtime also checks the selected Desktop profile's workspace URL and selector headers
before authentication, so a retained plugin cannot route another workspace's assignments.
CLI controls do not authenticate routing or call the shared route validator. Desktop validates
the current Desktop profile candidate list at session start and before child selection after
profile edits. Session controls retain their generated identity, so explicit off survives edits.
Empty or rejected inventories disable the session until a new session or explicit on.
Prompt and compaction hooks require a matching cached successful
verdict before enabling orchestration. Missing or rejected verdicts return disabled context
without validation requests; startup authentication or cache-write failures allow later routing retries.
Routing needs no downloaded skills or connectors. This control does not enable CLI routing or MDM.
Enabled Cowork plugins include their own `smart-router` skill and native on/off commands.
Session toggles write only hashed, workspace/config/session-scoped `.cowork.json` controls,
not workspace preferences, and require no feedback. The managed recipe plugin consumes those
controls and freezes attribution per main turn and per child, persisting child snapshots in
its native store. Its environment-set observer initializes attribution when Cowork loads late.
Downloaded skill additions and removals resync the plugin; project-local,
user-authored, and other-workspace skills are excluded. The user-scope source lives at
`~/.ucode/claude-cowork-marketplace`. Default configure and `--user` both write only
this user source, the user 3P profile, and native Cowork registration/cache, even when saved
scope is `global`. They never publish or remove root Desktop files. Explicit `--global`
is detected by the command-local `machine_wide_only` switch and skips ordinary Desktop
profile/plugin setup and instead provisions Desktop through macOS MDM. CLI-agent behavior
is unchanged by these Desktop guards.
Ordinary plugin setup requires Desktop's local account/org directory and uses scoped
`claude plugin ... --cowork --json` with `CLAUDE_CONFIG_DIR`. First configure skips if no
Cowork sessions directory exists. An earlier root-source registration switches to the
user source without deleting root files or creating a duplicate plugin. Content-derived
manifest versions and an explicit native update refresh changed skills/MCPs in the user
cache. A pre-existing org-plugins/ug copy blocks duplicate loading.
`~/.ucode/claude-cowork.json` records the account/org in version-1
state. Account changes clean up the prior account before generation; no configure/revert
lock, pending-cleanup queue, or migration bookkeeping is added. UG replaces the whole
generated user marketplace, including manual edits. Its writer retains staged replacement
and rollback. Native refresh failures retain the source/state for retry/revert. A failed source switch
restores the previous marketplace/plugin through native commands when possible, and
reports a failed recovery with configure retry instructions. Ordinary
revert removes user source/registration and attempts macOS MDM cleanup. Explicit MCP/skill changes resync this source;
launches do not. The privileged bundle writer is used only for MDM publication; its
macOS worker uses the existing on-demand sudo path, validates caller ownership of staged
files, and rejects links/special files before copying into a root-owned destination.
Staged replacement restores the previous bundle if publication fails.
The macOS Desktop MDM mode requires preinstalled, root-owned shared UG/Python,
Databricks CLI, and Claude CLI runtimes. It publishes the managed plist with
`managedMcpServers` and `toolSearchEnabled`, shared helpers, and a required organization
plugin at `/Library/Application Support/Claude/org-plugins/ug`. That plugin contains
skills/assets, connector guidance, and warming hooks, with no MCP declarations.
It reuses the normal generator and content-derived version, with matching `version.json`.
Desktop loads the organization plugin itself; no LaunchAgent, timer, per-user marketplace
sync, deployment descriptor, or `desktop-mdm-sync` command is installed. No administrator-local
profile, skills, or credentials are copied. Provisioning reuses one token and existing
bundle/atomic writers; rerun configure after partial publication failure. Existing auth,
MCP proxy and tracing commands are unchanged; users authenticate with their own OAuth profiles.
A foreign policy is recognized by its credential helper and preserved. Generated root files
belong to UG and are replaced. Desktop provisioning failures warn without failing CLI setup.
Ordinary `ug revert` attempts user and machine cleanup; failed MDM cleanup warns,
continues other cleanup, and retains UG state for retry. Revert has no scope flags. Earlier marketplace/LaunchAgent
builds require manual migration; remove prior UG marketplace registrations to avoid duplicate
skills/hooks. Restart Desktop after updates. Native organization-plugin delivery remains a
validation gap. See the deployment guide before migration or rollout.
Windows explicit global setup publishes native-view HKLM Desktop policy, a required
organization plugin with connector guidance/hooks, and isolated shared Python helpers under
Program Files. Workspace-managed configuration is optional: without it, UG discovers
Claude models without managed connectors/tracing. Workspace-skill delivery is deferred.
Desktop setup never changes Claude Code settings, which match macOS. Desktop helpers use
the consuming user's deterministic OAuth profile, with provisioning credentials/config
overrides removed. Protected ownership tracks registry values across
configure/revert; unrelated policy and local profiles are preserved. Desktop and managed MCP
failures are handled as on macOS: they warn rather than failing configure. Shared
runtime installation is still external. Native global auth/MCP/UI validation remains required;
see docs/claude-desktop-mdm.md.
Cowork uses short service-first aliases for generated UC MCP names, with collision qualifiers;
custom registration names and full proxy URLs are preserved. Its name and display name
are `ug`, with plugin ID `ug@unity-gateway-cowork`. Reconfigure removes the old
`unity-gateway@unity-gateway-cowork` registration only after installing/updating `ug`;
revert removes both IDs. Use Desktop's exposed native connector names, not old plugin-prefixed names.
Claude Code also receives `ug@unity-gateway-code` in its regular user plugin scope,
shared with the Desktop Code tab. The generated source lives at
`~/.ucode/claude-code-marketplace`, with its config root recorded in
`~/.ucode/claude-code-plugin.json`; native plugin installation owns only that
marketplace's `extraKnownMarketplaces` entry and its `enabledPlugins` entry.
This plugin contains only the generated `unity-gateway-connectors` skill with Code-specific
authentication guidance and native MCP registration names. Existing MCP registrations and
downloaded skill files stay in their native locations; Cowork hooks are not installed in Code.
Code setup is independent of Cowork account discovery and best-effort; explicit `--global`
skips this user-scope plugin too. Model-configured Claude and
explicit Claude MCP clients are eligible. Managed configure refreshes Code after successful
MCP reconciliation even if skill downloads fail. Model-configured Claude also syncs native
Desktop connectors on skill failure, while leaving the existing Cowork skill plugin intact.
MCP updates refresh eligible plugins, and revert removes both while preserving
unrelated plugins.
Code and Cowork skill templates live in `src/ucode/agents/desktop/connector_skills/`;
the generator inserts connector names and bounds each description.
See `docs/claude-desktop.md` for native validation limits and revert behavior.

<details>
<summary>Genie Code CLI</summary>

Fields live in `~/.genie/config.toml` or `$GENIE_HOME/config.toml`. Genie is a user-only
integration. Explicit `ug configure --agents genie` registers workspace MCP servers through
`ug mcp-proxy`, and makes downloaded home skills available
in Genie's user skills directory. Project downloads use `.agents/skills`. `--global` skips Genie.
Genie selects its own workspace and models and may require onboarding or OAuth sign-in. UG cannot
set or verify Genie's model workspace. MCP servers use UG's saved workspace.
Managed MCP delivery excludes `system.ai.genie_one_mcp` for Genie only, leaving it to
Genie's native integration. Older Genie versions without native support do not receive
Genie One through managed setup. Reconfigure removes unchanged UG-owned duplicates.

| Field | Behavior | Notes |
|-------|----------|-------|
| Workspace and model settings | Ignore | Genie controls its own model workspace. |
| `GENIE_LAUNCHER` | Launch-only | Set to `ug` in the Genie process for future native attribution support. |
| `mcp_servers` | Merge | Add and remove only UG's entries, preserving other servers and settings. |
| `skills` directory | Merge | Copy tracked home downloads when no same-named Genie skill exists. Their existing download records include the copy so skill removal cleans it up. User-authored skills are preserved. |

</details>

<details>
<summary>Codex</summary>

Fields live in `~/.codex/ucode.config.toml` and `/etc/codex/managed_config.toml`. On Windows the managed file is `C:\ProgramData\OpenAI\Codex\requirements.toml`, which omits `model` and `mcp_servers` and adds `env_http_headers` for the launch-scoped headers.

| Field | Without managed config | With managed config | Notes |
|-------|------------------------|---------------------|-------|
| `model_provider` | Create/replace | Create/replace | Gateway provider (`Databricks`) |
| `model` | Ignore | Create/replace | The config's default model |
| `model_providers.Databricks` | Merge | Merge | Provider block: name, gateway base URL, wire API, `ug` auth command; other keys left alone. A relayed (ChatGPT subscription) provider sets `requires_openai_auth` instead of the auth command. For a list containing relay models, explicit configure prepares managed settings before ChatGPT login by relaxing only unchanged ug-owned provider-selection locks. Gateway authentication remains available; published or independently managed authentication remains authoritative. The CLI also selects relay mode for an explicitly selected model service with an OpenAI seat destination (primary or fallback), or for a signed-in user with such a service in their static list |
| `http_headers` | Merge | Merge | In `[model_providers.Databricks]`; merge `ug`'s routing headers by name, admin headers added under managed config. `UG_HEADERS` names not already present are added for the launch only, never a file: each value goes in a `UG_CODEX_LAUNCH_HEADER_<n>` variable of the launch's environment, and the `-c` flags name it under `env_http_headers`, so no value reaches the command line. On a host that serves several workspaces, the workspace selector headers are added last |
| `model_provider`, `model_providers.DatabricksRelay` (app) | Ignore | Ignore | Explicit `ug configure` writes the user-scoped Codex Desktop relay provider using the existing background service. Direct providers retain their MPS header; relay-backed model services use the same subscription relay with model-aware routing. No gateway credential exporter or local session credential is configured. User-defined providers and unrelated settings are preserved. |
| `model_catalog_json` | Create/replace | Create/replace | In `~/.codex/config.toml`, ug references its catalog for a static model list. Desktop keeps a separate `codex-model-catalog-desktop-relay.json` for a configured subscription model-service catalog. CLI discovery can update its own catalog independently. Without a provider or UC location, the system `config.toml` (`/etc/codex/config.toml` on Linux and macOS, `C:\ProgramData\OpenAI\Codex\config.toml` on Windows) also names `ug`'s machine-wide `ug-model-catalog.json` as an overridable default. When `UG_SKIP_CODEX_CATALOG_BUILD` skips a static-list build, ug drops only its own profile-layer reference and leaves the app, system, and live Desktop relay references as they are |
| `otel.trace_exporter` | Ignore | Create/replace | In `~/.codex/config.toml` when the config enables tracing, for Codex desktop; another exporter and other telemetry settings left alone |
| `mcp_servers` | Ignore | Merge | Managed file; add/update the config's MCP server entries, other entries left alone. A same-name entry in `~/.codex/config.toml` of the other transport (stdio vs HTTP) is removed, since Codex would merge the two into an invalid entry |
| Smart Router and Smart Router Orchestrator hooks | Merge | Merge | Published global configuration installs fixed, protected UG hooks in native requirements and preserves the published administrator hooks and trust restrictions. Routed `ug codex` sessions use those hooks without a user trust prompt; other installations use launch-only hooks under normal Codex trust. `features.hooks` is enabled for a smart-routed launch |
| Codex Desktop smart routing | Opt in | Workspace default or opt in | Use the managed spawn hook when installed. Otherwise merge one UG `PreToolUse` group into the user's `hooks.json` and approve its exact native hash. Enable code-mode collaboration in UG-generated v2 code-only catalogs when routing is on. |
| Native v2 collaboration | Launch-only (-c), never written | Launch-only (-c), never written | `features.multi_agent_v2.non_code_mode_only=false` and matching `root_agent_usage_hint_text` / `subagent_usage_hint_text` override saved values for the session; only for smart routing on Codex 0.171.0 or newer. User config files, general developer instructions, and native delegation-mode controls are preserved |
| Smart Router footer | Launch-only (-c), never written | Launch-only (-c), never written | On routed Codex 0.171.0 or newer, enable `features.tui_extensions_statusline`, select `tui.status_line_provider`, and add only `mcp_servers.ug-smart-router-statusline`. The app-server owns the session-local stdio provider; the terminal client receives the feature and selection overrides. Routed launches require stable 0.171.0 or newer through the existing upgrade gate. Saved footer settings and unrelated MCP servers are preserved. The footer relies on that launch gate; do not add a second version probe |
| Smart Router native metadata | Launch-only (-c), never written | Launch-only (-c), never written | A `ug codex` launch adds `responses_api_metadata.default_model` — the default model set in Codex's settings (the workspace's published default or the `model` key in its config files), absent when none is set — and a routed launch also adds `responses_api_metadata.smart_router_recipe_name`, the configured recipe. The app-server interposer updates `smart_router_state` per main turn; spawn hooks stamp child task names. Reserve the state key for the interposer; a static config value would override turn updates |

</details>

The ChatGPT desktop app (Codex desktop) reads these files too. The required **Codex desktop
inference** integration jobs on macOS and Windows open a pinned build after managed `ug configure`
and require a completed system.ai turn; see `tests/integration/README.md` to bump a pin.

<details>
<summary>GitHub Copilot in VS Code</summary>

Fields live in the VS Code user `settings.json`. `ug`'s extension writes them when it starts, from the `ug-config.json` that `ug configure` packed into it, and records what it wrote: once a configure no longer asks for a field, the extension removes the value it wrote, and a value the developer changed since stays. `ug revert` removes them before it uninstalls the extension, from the user `settings.json` and each profile's, except a value the developer changed; for an OTel agent, a changed `otlpEndpoint` keeps its whole group. A `settings.json` with comments is left alone, and revert names the fields to remove.

| Field | Without managed config | With managed config | Notes |
|-------|------------------------|---------------------|-------|
| `github.copilot.chat.otel.enabled`, `.exporterType`, `.protocol`, `.otlpEndpoint` | Ignore | Create/replace | When the config enables tracing for Copilot: the local agent exports protobuf to the extension's loopback receiver, which forwards traces to the gateway |
| `chat.agentHost.otel.enabled`, `.exporterType`, `.otlpEndpoint` | Ignore | Create/replace | When the config enables tracing for Copilot: the Copilot CLI agent exports to the same receiver |
| `chat.defaultModel` | Ignore | Create/replace unless the developer set their own | The config's `default_model` for Copilot, when VS Code's models include it: the model new chat conversations start on |

</details>

<details>
<summary>GitHub Copilot app</summary>

Fields live in GitHub Copilot's device managed settings (`/etc/github-copilot/managed-settings.json` on Linux, `/Library/Application Support/GitHubCopilot/managed-settings.json` on macOS, `%ProgramFiles%\GitHubCopilot\managed-settings.json` on Windows), which every Copilot client on the machine reads, for every user. Only bare `ug configure` writes them (a terminal and `sudo`; on Windows, elevated). `--global`, `--user` and `UG_SKIP_OS_SETTINGS` skip them.

| Field | Without managed config | With managed config | Notes |
|-------|------------------------|---------------------|-------|
| `copilotInferenceUrl` | Create/replace | Create/replace | Only for a seat-relay Model Provider Service on Copilot runtime 1.0.119 or later: `http://127.0.0.1:<background service port>/copilot-seat-relay`, ug's relay in its background service, written only once the relay answers. The app, Copilot CLI and VS Code then all send their built-in model turns there, for every user of the machine (the relay serves only the user who configured it; `ug status` and `ug doctor` say so, `ug configure` doesn't); `ug copilot` and VS Code's seat-relay sessions refuse to start while another program holds that port. A value ug didn't write, or an administrator's `copilotInferenceAuthProvider`, is left alone. Revert removes it, then stops the relay |

</details>
