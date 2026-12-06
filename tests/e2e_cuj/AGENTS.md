# Dedicated-workspace CUJs

Name CUJ files `test_cuj<N>_<topic>.py` and give each a module-level
`CUJ_NAME = "CUJ <N> · <topic>"`. CI discovers every file and runs it on its own runner
as `E2E CUJs · <CUJ_NAME>`.

Each CUJ owns a separate workspace. Subclass `BaseCujTest` from `base.py` and set
`WORKSPACE_URL`. Setup provides `self.workspace`, a Databricks SDK client using
`UG_CUJ_SP_CLIENT_ID` and `UG_CUJ_SP_CLIENT_SECRET` with OAuth M2M authentication.
A CUJ that needs another identity overrides `CLIENT_ID_ENV` and `CLIENT_SECRET_ENV`
with its credential environment-variable names.
The workspaces share one metastore, so metastore-scoped fixture names belong in
`helpers/constants.py`; keep each workspace URL in its test class.
All workspace configurations are READ ONLY. Never create, publish, update, delete,
or restore workspace configuration, including during setup or teardown. Validate
the preconfigured workspace and fail on a mismatch; never repair it. Concurrent
runs may read the same CUJ workspace. Do not add reservations or remote lock files.
Keep local homes, task files, and artifacts isolated per run. No stubbed configuration.
Use `CLAUDE` / `CODEX` from `helpers/constants.py`; reject unsupported agents explicitly.

Before adding any helper, search the existing test utilities and installed SDK for
equivalent functionality. Reuse them directly; never build a parallel HTTP/auth
client, session harness, terminal driver, or workspace CRUD layer. Workspace
helpers must use the base class's authenticated `self.workspace` client: generated
SDK read methods first, `api_client.do` with GET for uncovered config/catalog
endpoints. Keep only CUJ-specific behavior and explain why existing helpers cannot
provide it. Do not add a framework or abstraction for hypothetical future tests.

Run from the repository root:
`uv run pytest --confcutdir=tests/e2e_cuj tests/e2e_cuj`.
This keeps the parent suite's mocked fixtures out of CUJs.

Use `helpers/tui_request_recorder.py` when a CUJ must assert the real HTTP requests
made by an interactive agent. Start one recorder per class-scoped CUJ scenario,
configure its isolated `ug` session with the recorder URL, and keep the CUJ's
workspace URL as the recorder's upstream. Use sequence checkpoints to separate
fresh TUI sessions.
Assert individual JSON fields through `RecordedRequest.payload`, for example
`request.payload["task"]["prompt"] == expected_prompt`. Raw bytes remain available
as `RecordedRequest.body`. Authorization, cookie, and token headers are redacted.
Use `recorder.response_for(request)` to inspect the status, headers, or JSON
payload returned in response to that exact request.

Reuse `tests/integration/utils` session, terminal, file-task, and transcript helpers
directly. Importing helpers does not load that suite's conftest. Never use its
managed-config stub helpers. CUJ adapters retain strict routing/model correlation,
reject unexpected permission prompts, and keep local agent settings in temporary homes.
In `helpers/evidence.py`, `ClaudeCujHelper` and `CodexCujHelper` implement
`_completed_turn` and `_assert_applied`; `BaseCujHelper` holds common model checks.
`get_cuj_helper` is the single agent selector and rejects unsupported agents.

CUJs assert model behavior, not answers. Each model turn needs only a successful (2xx)
non-empty reply: an API error, an empty reply, or no reply fails. Never assert answer
text, file reads, tool output, or task completion. MCP CUJs additionally assert that the
MCP tool was actually called (a verified tool receipt), but not the content of its
output. Routing and delegation CUJs assert that the Smart Router call was made and that a
subagent spawned with the router-selected model, read from UG's own records
(`requested_model` decisions and the child's `turn_context`), never the backend response
model name. A child that refuses or does partial work must not fail. Keep each CUJ's own
setup checks (install/configure, model picker and discovery) and the negative controls:
no router call, no spawned child, a model mismatch, an API error, and no reply all fail.
Assert through the shared helpers in `tests/integration/utils/evidence.py` —
`FileTask.turn_finished`/`spawned`, `assert_subagent_routed`,
`assert_inference_evidence`, `assert_no_terminal_api_error` — rather than per-test
assertions.

Model evidence combines observed gateway requests/responses with native completed-turn
records (a completed turn is any nonempty reply); neither routing banners nor native
records alone prove an applied decision.
`assert_models` checks a canonical native model set and `assert_served` a paired HTTP 200.
`Workspace.agent_configs` splits a published config by agent.
`helpers/mcp.py` names the dashed server a managed MCP service registers as.

`test_cuj2_mps_mcp.py` runs independently collected cases against a permanently
preconfigured workspace: configuration, Codex, Copilot and Claude inference, and a Claude routing case. `test_cuj2_skills.py`
adds the named-skill cases against the same workspace. Each case
reads and validates the exact three-agent MPS/MCP shape. No case creates, updates, deletes,
or restores CodingAgentConfig. The fixture's final read-only equality check is the only
workspace mutation guard. The test uses the shared `UserSession`, `Workspace`, and
`TuiRequestRecorder`, `AgentTerminal` (via `helpers/terminal.py`), and integration
transcript readers directly. The configuration case verifies the selected sandbox service
and generated MCP listings; live `run_code` execution remains deferred because MAS cannot
downscope the CI service principal.

Use a clean disposable POSIX runner without existing machine-wide agent settings.
Install the intended versions of `ug`, `claude`, `codex`, and `databricks` on PATH.
The terminal helpers also require `pexpect==4.9.0` and `pyte==0.8.2`:
`uv run --with pexpect==4.9.0 --with pyte==0.8.2 pytest --confcutdir=tests/e2e_cuj tests/e2e_cuj -v`.
Collection with `--collect-only` does not authenticate or contact a workspace.
Only the short-lived bearer is forwarded to agent processes, never the SP secret.

Artifacts are written beneath pytest's per-scenario temporary directory, printed during setup.
