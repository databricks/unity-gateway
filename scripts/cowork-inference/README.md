# Cowork desktop tests

`UG_COWORK_MODEL` accepts the canonical model or its Desktop wire ID. Both native runners
resolve the canonical name to the expected profile entry using the independent discovery
evidence helper. `UG_COWORK_VERIFY_MODEL` remains the canonical response-model identity;
it is checked against real assistant responses, excluding synthetic recovery records.

The `cowork-inference-windows`, `cowork-inference-staging`, and `cowork-inference-macos` jobs in `.github/workflows/integration.yml` exercise real
Claude Desktop inference, local file reads, and native skill execution through Unity Gateway
on disposable Windows and macOS runners. All three tasks run sequentially in each blocking job;
the staging lane splits them across parallel matrix legs on one runner each.
It runs after lint for same-repository PRs, main pushes, scheduled CI, and manual
CI dispatches. It skips merge-group runs and fork PRs, which lack the required
credentials. Authorized fork-integration runs test the pinned commit.
The job is required by the integration gate, which feeds the required `e2e` check.
Desktop jobs always test the checkout with their pinned dependencies. Manual UG/CLI
version, package-index, entry-point, and dependency overrides apply to CLI jobs only.
Every integration job must succeed; failure, cancellation, or a skip blocks the gate.
A [20-run fresh-Windows soak](https://github.com/databricks/unity-gateway/actions/runs/42240639887)
passed without retries before enabling the inference gate. File/skill tasks have separate
live validation; that soak does not establish their flake rate. Whole-test retries are not used.

Both platform installers run `update-policy.py` before the first Desktop launch, including
verified-app/cache hits. It requires `GITHUB_ACTIONS=true` and sets Anthropic's documented
[`disableAutoUpdates` managed policy](https://support.claude.com/en/articles/12622667-enterprise-configuration-for-claude-desktop):
a boolean in `/Library/Managed Preferences/com.anthropic.claudefordesktop.plist` on macOS,
and a DWORD value of `1` in the 64-bit `HKLM\SOFTWARE\Policies\Claude` key on Windows.
Existing policy values are preserved and readback must confirm the setting. This keeps
baseline, file, skill, MCP and routing tests on their verified pinned build instead of
allowing an updater to stop a running task. Later per-user profile/MCP configuration does
not overwrite the machine policy. Ordinary UG installs and user settings are unaffected.
Local checks exercise policy preservation, malformed input, atomic-write failure, Windows
registry readback and installer ordering. [Run 47450786025](https://github.com/databricks/unity-gateway/actions/runs/47450786025)
confirmed native policy consumption on both platforms: Desktop logged `Auto-updates disabled
by enterprise policy`. Windows used its cached MSIX and macOS its cached archive; the macOS
verified installed-app cache-hit path still has ordering coverage only.

Set `UG_COWORK_VERIFY_MODEL` to a canonical service ID for target-model selection.
File/skill/MCP evidence requires a completed non-empty native reply and correlated successful
tool calls. Explicit tasks, routing parents and routed children all use one generic model-family
check: the expected base ID must appear as a case-insensitive response keyword, with digit-separated
dots equivalent to dashes. Token boundaries and longer matching IDs from the UG inventory distinguish
model variants. Dated/provider-prefixed Claude responses use that same rule, without per-model
constants or special cases. Missing/unreadable inventory fails explicit tasks clearly. No deployment
suffix is enumerated or removed. Synthetic recovery records do not prove completed inference.
Routing evidence instead requires each UG decision's `requested_model` to equal its
`selected_model`, matching the CLI hook integration contract, and the completed native receipt
to resolve to that selection. Missing or mismatched UG request records still fail.

Two additional macOS file-task sources select `system.ai.gpt-6-luna` and
`system.ai.glm-5-3-flash` through their numeric Desktop IDs. Each runs baseline inference
and reads a hidden file through the native UI, requiring completed inference and successful
file-read evidence. Each keeps its own blocking time budget, as the other sources do.

The test installs a signed, SHA256-pinned Claude MSIX and drives the real app
through Windows UI Automation. `--force-renderer-accessibility` exposes the app's
accessible controls. Controls are polled until enabled and visible, with a 60-second deadline per
transition. No preliminary launch or virtualization check is needed.

The test installs UG from the checkout, runs `ug configure` with the existing
`UCODE_TEST_WORKSPACE` and `DATABRICKS_BEARER` CI secrets, and checks the generated
gateway profile. UG detects the installed Windows MSIX package and executable,
then creates `%LOCALAPPDATA%/Claude-3p/configLibrary` before the first launch.
The test does not create that directory or write UG's configuration itself.
UG allows 30 seconds for the Windows package query and distinguishes a missing
installation from a query timeout, PowerShell launch failure, or package-query error.
Detection failures still fail the test; the inference assertion is unchanged.

Cowork model-source coverage:

| Source | `ug configure` | Target model | Windows lane | macOS lane |
|--------|----------------|--------------|--------------|------------|
| Databricks Hosted | no `--provider` | `system.ai.claude-haiku-4-5` | `cowork-inference-windows` | `cowork-inference-macos` |
| Anthropic MPS | `--provider main.ucode.dont_delete_ci_company_anthropic_mps` (staging) | `claude-haiku-4-5-20251001` | `cowork-inference-staging` | — |
| Anthropic relay MPS | `--provider main.ucode.ci_e2e_anthropic_relay_mps` | `claude-haiku-4-5-20251001` | `cowork-inference-windows` | `cowork-inference-macos` |

The non-relay service lives in the staging workspace that the CLI `anthropic-mps` tests use.
Staging rejects GitHub-hosted runners, so the Windows Desktop tasks run in their own
`cowork-inference-staging` job on `databricks-protected-runner-group`, beside that lane's CLI
shards instead of after them. The job splits the four checks into three parallel legs —
inference with the skill task, the file read, and the MCP web search — because the provider
service serves the lane's concurrent Claude shards already, reports no configured rate
limits, and each check issues only a handful of tiny requests. Each leg completes Desktop's
first-launch gateway onboarding. The skill leg also runs the full inference check, because
its plugin commands reuse the inference task's Cowork account directory on the same runner.
The file and MCP legs each assert their own completed task without repeating that baseline
inference assertion. The Databricks CLI is installed and exposed on PATH before the checks, as in the
CLI lanes: Desktop's credential helper and the connector proxy resolve the `desktop-ci` PAT
profile through `databricks auth profiles`, and this lane carries no `DATABRICKS_BEARER` to
short-circuit that resolution. It skips merge-group
runs like the other Desktop lanes. The protected runner reaches packages only through the
internal PyPI and npm proxies; the Claude installer still downloads directly. Desktop's
credential helper authenticates with the lane's `ug-ci-sp` service principal through
`DATABRICKS_BEARER_COMMAND`, which reruns `bearer-token.py` to mint a fresh M2M token on each
fetch, so long tasks don't outlive the one-hour token; its mint retries resolver outages
(EAI_AGAIN and EAI_NONAME) alongside the other transient transport failures. Direct Anthropic
MPS Cowork coverage runs on the protected Windows staging runner; macOS covers Databricks
Hosted and relay MPS. The configuration check requires the profile's
`Databricks-Model-Provider-Service` header to equal the selected
service (absent for Databricks Hosted), and requires the credential helper's `--relay` and
`--claude-binary` arguments exactly when the source is a relay.

The relay entry alone receives the existing `CLAUDE_CODE_OAUTH_TOKEN` secret (a long-lived
`claude setup-token` subscription token) in every step that launches Desktop. Desktop
inherits it and passes it to UG's relay credential helper, which returns it as the inference
token without running `claude auth`, plus the Databricks token in the separate gateway
header. No Claude.ai sign-in or browser is involved. When the token expires, every relay
entry fails until the secret is rotated.

The test accepts gateway onboarding and opens Cowork. Desktop opens on its own default
model, which is the first configured model: that is the target for Databricks Hosted and
the single-model Anthropic MPS, but not for the relay MPS, which lists every Claude model.
When the picker shows another model, the test selects the target label in the model
picker, then requires `Model: <label>`; the opening model is recorded in the evidence.
It submits a number-conversion prompt and requires both `Claude responded: 48213`
in the conversation pane and `Claude finished the response` within four minutes.
The prompt spells the number in words so echoing the input cannot pass.
On Windows, an assistant API error fails immediately and records the redacted provider error
in the job log and `native-launch.json`, instead of reporting a generic response timeout.

After inference, three fresh Cowork tasks run through the same native UI:

1. Create `Documents/CoworkProbe/input.txt` with a random value absent from the prompt.
   Select that folder through the native picker and choose **Allow** for this task. On Windows,
   wait for native folder field 1152, verify its Win32 `Edit` class, set and read its path once,
   then select the folder. Redacted UI snapshots capture the field class, value and focus.
   Require a successful native `Read` call on that exact file, its contents in the
   matching tool result, and an identical completed assistant answer.
2. Install a local test skill through native `claude plugin ... --cowork` commands,
   using the account directory created by the inference task. Its instructions refer
   to a file containing another random value. Require successful `Skill` and `Read`
   calls, the reference file's value in the tool result, and an identical completed answer.
3. The hosted Desktop jobs set `UG_COWORK_MCP`, so the initial `ug configure` also passes
   `--mcp system.ai.web_search` (the service in `task-fixture.json`). The task requires the
   Desktop profile's `web_search` connector to be UG's stdio proxy for that
   service. Ask Cowork to search for Databricks' official website with that connector's
   `mcp__web_search__web_search` tool. On macOS, each shared Desktop session applies the managed
   `disabledBuiltinTools` setting before inference to remove the competing native `WebSearch`;
   the original profile is restored after final shutdown is confirmed. Require a
   successful `mcp__web_search__web_search` call with a nonempty query whose result contains a
   `databricks.com` or `www.databricks.com` URL, and a completed answer repeating one of those
   URLs, including its path, ignoring Markdown, trailing slashes, and the `utm_source` attribution
   parameter. Other query parameters and fragments must still match. Search ranking and wording are
   not asserted; Desktop's native web search cannot satisfy it. Desktop asks before the connector's
   first use; the task approves it (**Allow for this task** on Windows 2.42304.2, **Allow once** on macOS
   4.23118.0) and records the label. This runs in every Desktop job, including the staging
   `cowork-inference-staging` lane.
   UG writes the connector's absolute command from the `ug` on `PATH`, so both install scripts
   add the test runtime to `PATH`, as an installed `ug` would be.
   Desktop starts connectors with a near-empty environment, so the job's `DATABRICKS_BEARER`
   never reaches UG's connector proxy. These jobs therefore configure a PAT profile:
   `desktop-pat.py` mints a two-hour workspace PAT with the job's `DATABRICKS_BEARER`, or in the
   staging lane its `DATABRICKS_BEARER_COMMAND` (comment
   `ug-ci-cowork-desktop`), writes it to the `desktop-ci` profile in `~/.databrickscfg`, and
   `ug configure` runs with `--use-pat`. An always-run step revokes the PAT. Only its token id
   is kept outside the profile, the job masks it in logs, and evidence redaction covers its value
   and any `dapi…` token. PAT creation permits three DNS-resolution attempts with short
   backoff; HTTP failures, response loss, timeouts and TLS failures are not retried because
   creation may already have succeeded. Persistent DNS failures still fail setup. macOS allows
   120 seconds for the helper, covering three 30-second socket timeouts and 2/4-second DNS
   backoff; DNS and response-body reads can still hit that outer limit. Allowlisted
   phase/attempt/elapsed diagnostics go to `desktop-pat-create.json`, including parent timeouts;
   token stdout, headers and arbitrary stderr are excluded. A timeout leaves creation outcome
   unknown; this does not add retries or reconciliation for potentially minted tokens.

`session-evidence.py` reads the native Desktop transcript belonging to the submitted
prompt and requires an assistant `end_turn`. Every prepared macOS and Windows file, skill,
MCP and routing task prefixes its fixture prompt with a fresh `Task <nonce>. ` identifier,
recorded in `task.json`. Matching the full prompt in a native user message prevents a recent
metadata write from selecting an older task with the same base prompt. Transcript mtime
remains a candidate filter; native prompt timestamps are not required. File and skill checks
also require a successful Read of the expected file and matching answer; unrelated sessions
and echoed prompts cannot satisfy these assertions.
Follow-up checkpoints use the latest nonempty string `uuid`, ignoring trailing native
metadata such as `last-prompt` and `atis-latch`; a transcript without a valid UUID fails.
`tests/test_cowork_session_evidence.py` exercises these rejection cases offline.
Each task selects and checks the target model the same way and has a five-minute response limit.
Windows stops Desktop between tasks. Each macOS source keeps one Desktop process and VM
for all of its checks, opening a fresh task for each capability. The skill is an ordinary user-authored plugin;
this does not verify Unity Catalog skill downloads or UG's downloaded-skill propagation.
On macOS, Desktop copies installed plugins into its native runtime directory. The test
identifies the copy by matching both the skill instructions and random reference-file bytes
against the installed fixture, then requires a Read of that exact runtime path. Evidence
stays pending until that copy exists; ambiguous copies fail. Both platforms build prompts and
the skill fixture from `task-fixture.json`. File-path comparisons remain case-sensitive on macOS.

## Smart Routing

Each platform runs one Smart Routing journey: enable routing, complete a simple delegated
inference task, disable routing, and complete another delegated task. Windows uses
`test-task.ps1 -Capability routing`, followed by `-RoutingDisabled`; the consolidated
macOS Databricks Hosted leg runs `macos/terminal.py --capability routing-on`, followed by
`routing-off`, as separate check steps. Both select
Sonnet 4.6 as the parent through the native model picker and toggle routing through
installed `ug cowork-smart-routing` commands. Each macOS routing check configures routing
and opens a new task in the same Desktop process. Before the first VM warm-up, the
shared routing lane completes native onboarding, enables the UG routing plugin,
and closes Desktop as required by the setup command. Reopening loads the command
catalog with the plugin present; all functional tasks then share that process and VM.
The off check
enables then disables routing before its task; the on check additionally checks
off/on toggles within the same task. Their evidence is separate.

Every macOS Desktop launch must record current-launch `[VM:start] Startup complete`
before an actual test prompt is submitted. Onboarding, model selection and a small
setup-only warm-up task request startup: opening Cowork without a task produced no
VM-start or guest-boot events in native CI. The warm-up must finish before opening the
first test task, and its reply does not satisfy any functional assertion.
MCP checks wait for a new `web_search` connection from the current Desktop launch and
recheck VM health after connector readiness, before preparing or opening the functional MCP
task. Every launch, including one started by another check, saves its connector log checkpoint
before Desktop starts. The connector warm-up keeps stdin open for a bounded, validated MCP
initialize response and records only status and local backend identifiers. `mcp-backend-reuse.json`
reports a match only when a Desktop descendant connects to the same backend PID and port.
Sampling starts at the Desktop launch and preserves a match across the shared session; separate
early and late artifacts retain the observations. Missing socket evidence is not proof of a
different backend. When process inspection is permitted, early evidence also compares the
connector's process-start environment with the two warm-up inputs in memory, recording only
allowlisted differing key names, the count of other differences, external-command and working-directory
inclusion flags, and whether its working directory matches the warm-up. It records no environment
values, paths or hashes. The relay PATH shape uses fixed public-directory labels, indexes into
the probe's PATH, empty markers and an unknown count. Unknown components may also match
zero-based file and line indexes in `/etc/paths` followed by sorted `/etc/paths.d` files;
file names and values are omitted. Bounded account-shell probes compare four fixed shell modes
against inherited and default-filtered caller environments, including ordered deduplicated unions
with caller PATH. Only candidate names, statuses and equality booleans are saved. Process-start comparisons cannot detect
later in-process changes; executable, package and source timestamps are not compared.
The warm-up remains diagnostic and
does not replace the MCP tool assertion. After VM readiness, warm-up completion gets its separate 240-second
allowance, capped at startup's absolute deadline plus 240 seconds. A warm-up retry still needs
remaining startup time; functional work starts only after warm-up completes and is never
replayed. The probe-wide alarm continues to bound the full journey.
A native guest connection timeout or startup failure permits up to five total launch attempts
within a 1,500-second startup budget. Each retry waits for automatic recovery to
exit (up to 30 seconds), stops remaining Desktop processes, and takes a fresh log checkpoint.
Pre-functional navigation readiness timeouts can also restart Desktop, at most twice inside
those same launch/startup caps, after confirmed shutdown. Sidebar expansion is pressed once;
its transition has a separate bounded wait clipped to the startup deadline. Snapshot subprocess
timeouts keep polling within that wait's remaining time; only exhausted readiness waits or
timed-out setup actions request a relaunch. Authentication,
configuration, unknown UI errors, missing/rotated evidence, exhausted startup budgets and
functional assertion failures are not retried. Both UI and VM retries require an `available`
or `missing` current-launch evidence summary first. Rotated, unreadable, oversized or invalid
checkpoint evidence fails without relaunch, after full process cleanup; a genuinely absent
log or a readable log with no new markers still permits bounded setup recovery.
Attempt timelines, failed UI snapshots and
redacted native logs are retained.

All checks share the successful launch checkpoint and recheck VM health before tasks
and process handoff. Routing checks also recheck startup health before session toggles.
Final job cleanup verifies readiness before intentional shutdown and ordered startup/shutdown
evidence. Each check retains its own result and redacted log slice. A completed task that fails
its assertions can keep a healthy Desktop session for later independent checks; that original
failure remains recorded. Saved handoffs correlate the owning check, outcome and idle proof
with that result. A later terminal Desktop death/health failure preserves quarantine only
when the workflow confirms that exact check already failed in non-strict quarantine mode,
the correlated result still proves idle work, current-launch VM evidence is available and
contains startup completion, and shutdown/state clearing both succeed. The saved checkpoint
survives a dead-process load error; missing, rotated, unreadable or incomplete VM evidence
never qualifies for quarantine softening. A healthy stop still requires an ordered shutdown
marker; missing that marker alone is an evidence failure, not a terminal VM-health failure.
Known pre-stop Desktop death or explicit guest-vsock/startup/reinstall failure remains eligible
only under the failed-check and trustworthy-evidence conditions above.
A late crash after a passed check remains a failure, including a check on the quarantine list.
Unknown provenance and diagnostic/stop/clear/restore failures remain fatal.
Interrupted, unfinished, unknown or unhealthy work clears the handoff
and stops Desktop, so the current independent check launches a replacement without replaying an
already-started task. Follow-up commands must also finish before a task counts as idle. The shared
MCP policy and original backup remain in place across recoveries. Cleanup steps have individual
ceilings totaling 12 minutes, added to the model-source job ceilings to preserve their prior
setup/work allowance; this is not a guaranteed reserve against setup overruns or runner loss.
Quarantine-list loading reports `loaded`, `loaded_empty`, `unavailable` or `invalid`. Missing or
invalid lists warn and retain the non-strict all-false fallback; strict fetch failures still fail. The workflow always stops
remaining processes, restores the MCP policy only after shutdown is confirmed, and removes private
process state/logs after successful cleanup. Each phase reserves
1,500 seconds for startup, 240 for warm-up completion, and the existing 900-second allowance
for configuration and functional work. Component tests exercise retry
recovery, exhaustion, cleanup failure, stale readiness and suppression of prompts until
readiness; native reliability requires repeated runs of the complete desktop job.
The startup window includes cold image preparation and all relaunches; a native run
spent nearly five minutes preparing its first image and exhausted 600 seconds during
attempt two. PR runtime budgets add the bounded startup/warm-up allowance once per
Desktop launch (one per source) to the previous task limits.

Each task asks a subagent for a greeting; no file or particular answer is required.
Enabled evidence checks every classifier decision's assignment digest, tool-use ID,
offered model and requested/selected model equality. Decisions for explicitly failed or
incomplete attempts remain diagnostic evidence; completed decisions must match the native
receipt's resolved model. A missing native outcome still fails. Backend response names do
not replace UG's request records. A parent or completed-child transcript turn that Claude Code
records as an API error (`isApiErrorMessage`, `apiErrorStatus`, or a synthetic "API Error"
reply) fails the task. Errors in failed or incomplete attempts are ignored, since native
recovery can replace them, but a routed child must still complete. The parent and each completed child need a
finished, non-empty reply from a real model; their reply text is not checked. A completed child
also needs a non-error native tool result. With routing on, at least one routed child must complete.
Disabled evidence requires the same completed task with no routing decisions or
UG routing roles in either the call or native receipt. Native recovery can create additional children; no exact call count
is assumed. Artifacts retain parent/child transcripts and routing history.
Pending results retain child transcript paths and routing history so timeouts still
capture useful evidence. Windows failures also retain up to 32 existing Claude process
records (PID, responding state, CPU time and working-set bytes) before cleanup in
`result.json`; a zero count is recorded as `not-found`, without inferring why the
process is absent. This external snapshot cannot establish native request dispatch.
macOS activity capture tolerates partial transcript lines
and preserves the original task error if diagnostic collection fails. For macOS file, skill, MCP,
and routing checks, `phase-timing.jsonl` records task, local-command and evidence-capture boundaries in that
capability's artifact directory; follow-up phases have their own files. Use the elapsed
values to distinguish UI submission, native completion observation and evidence collection.
Follow-ups record navigation, composer readiness/focus and keyboard input boundaries.
Session commands also record pre-send snapshot and Send boundaries. These separate UI overhead from native completion
without recording prompt text. PID lookups still validate the process and window but do not
walk the Accessibility tree; an already-open task reuses its navigation snapshot and still
requires the original page with an enabled composer before input.
Submission does not prove a network request was dispatched. macOS window and process unavailability
failures also record the timestamp, UI operation, kind (`window` or `process`), and native AX status
in `accessibility-failures.jsonl` (status zero means no AX code was provided or the reported code
was zero). The bounded artifact excludes control labels and text;
a capture failure preserves the original error. Windows checks model-label ambiguity using the
same matching rule as the picker.

A macOS **Show sidebar** press reporting AX invalid-element (`-25202`) is accepted
only after a fresh snapshot shows an enabled **Hide sidebar** button. The press is
not replayed; onboarding and new-task navigation still require their full destination
controls. Other AX errors and a missing postcondition fail with the original error.

For the file task, the macOS driver chooses an exact matching recent-folder path through the
visible UI when available; otherwise it uses the native picker. Both paths retain the
normal folder permission grant. It reuses the existing macOS pointer helper for
menu rows exposed as static text.

Focused real-app on/off verification passed on
[Windows](https://github.com/databricks/unity-gateway/actions/runs/46519795106) and
[Intel macOS](https://github.com/databricks/unity-gateway/actions/runs/46544975523).
The macOS verification restored trusted exact-lock dependency and CLI caches and
installed a wheel built through the internal package proxy. The isolated diagnostic
workflow is excluded from the implementation PR. Apple Silicon, organization-plugin
routing, GPT/OSS model compatibility, and the full integration matrix remain outside
these focused results.

## Dependencies

The official Claude Desktop 2.42304.2 x64 MSIX is pinned by URL and SHA256 once in
`integration.yml`'s workflow-level environment and installed by `download-desktop.ps1` in both
Windows lanes; the installer script also verifies the Anthropic signature. Installer
provenance comes from Microsoft's winget-pkgs catalog:
`manifests/a/Anthropic/Claude/2.42304.2/Anthropic.Claude.installer.yaml`.
Direct official Anthropic installer/runtime downloads were approved for these
disposable CI tests.

Python dependencies come from PyPI and Claude Code CLI 2.1.290 from public npm,
matching the existing GitHub-hosted Windows CLI integration tests. The macOS lane
installs Python dependencies at the versions and hashes in `uv.lock`. These public
package sources are approved for this CI job. Python 3.12 is selected explicitly;
Claude Code's native binary selection requires its npm postinstall script.
Package installation needs no JFrog credentials or GitHub OIDC permission. The staging lane installs the same
versions through the internal PyPI and npm proxies its CLI tests already use. It restores a pinned CLI and
a dependency-only Python runtime cache exported from `uv.lock`, saved only on main pushes before the
checkout is installed. Each run installs its own checkout (`--no-deps`, so the cached dependencies stay
lock-pinned), concurrently with the verified Desktop installation; explicit-ref runs bypass the caches.

Desktop and CLI versions are upgraded deliberately. For Desktop, update the official
URL and SHA256 together, keep signature/version checks, and run the native job on each
affected OS before merging. Desktop has a separate release cadence from Claude Code;
a CLI pin change does not update the app.

## Evidence and limits

Artifacts contain installer provenance, configuration status, UI control names,
window screenshots, native launch logs, and redacted task transcripts/results. Raw process logs stay outside the
artifact directory. Known bearer and subscription-token values, authorization bearer strings, `sk-ant-`
tokens, and JWT-shaped tokens are redacted before writing text artifacts; app profiles and credential files are not archived. Artifacts expire
after three days.

The named `desktop-ci` Databricks profile contains host/auth metadata, not a
token. No Claude.ai login is used. The test verifies the configured provider/model
and desktop response; it does not independently trace gateway HTTP requests.
Code-tab, MCP services other than `system.ai.web_search`, and file writes are outside these tests.
VM readiness is verified from current-launch native startup markers and process liveness.

## macOS

The `cowork-inference-macos` job runs the same inference, file-read, skill, MCP web-search,
and (for Databricks Hosted) Smart Routing journeys on a disposable
GitHub-hosted `macos-15-large` runner. Each model source is one leg that completes
onboarding and inference once and then runs its checks sequentially, as the Windows job
does. It has the same event guards and
required integration gate as Windows. Apple Silicon hosted runners are not covered:
Cowork was unavailable on the `macos-15` runner in the feasibility probe.
No dedicated Mac is required.

The macOS installer is Claude Desktop 4.23118.0, downloaded from Anthropic's official
universal ZIP. `macos/install-desktop.sh` pins its URL and SHA256, verifies its
code signature and Anthropic team ID, runs Gatekeeper assessment, and checks the
installed version. Dependencies use the same approved public npm/PyPI path as Windows.
The macOS CLI and Python dependency caches are saved only by main, before installing the
checkout or exposing credentials; explicit-ref fork runs do not use them. The cached runtime
holds exactly the `uv.lock` dependency set. Every run installs its own checkout into the runtime.

`macos/ui.swift` drives the installed app through native macOS Accessibility APIs.
The Python harness runs through Terminal to inherit the hosted image's existing
Accessibility authorization; it does not modify TCC or macOS security settings.
Folder-picker keyboard input uses System Events, as in the existing Codex macOS harness.
Accessibility checks and clicks stay scoped to the active native dialog. A missing permission
fails the job. UG configures the app through its public CLI,
then the test accepts gateway onboarding, opens Cowork, verifies the configured
model, sends the prompt, and requires both the exact answer and completion marker.
Navigation supports the Cowork tab and the task screen exposed under Claude in the
updated UI. It requires Scheduled, the prompt field, and Start task together before
proceeding; a tab name alone does not establish readiness. Start task may remain
disabled until the prompt is entered, and submission still waits for it to be enabled.
Every initial macOS prompt additionally requires the exact `New task - Claude` AXWebArea
before input. The routing journey retains its page while the initial task runs and refreshes its title
from a valid final response snapshot. Returning home before that final snapshot preserves
the earlier navigation target.
Same-task follow-ups require the original task page in the same readiness
snapshot as the enabled composer. Enter submits once from that focused composer;
native transcript receipts and visible output still determine success. Recovery through Recents
fails on missing or duplicate titles, while native session-ID/checkpoint evidence still
determines whether the command or task completed in the intended conversation. Renamed
tasks are not guessed. Windows currently runs only independent new-task cases through its
own visible-control checks; it has no corresponding same-task restore path.
JSON snapshots preserve multiline control values. Controls wait for an enabled exact label;
individual Accessibility timeouts retry only within the current wait's remaining budget.
If a completed task's routing-live or response snapshot loses its window during a recorded VM
reinstall, the harness waits for Desktop and reopens the original task page once without
resubmitting. It still requires the correlated transcript and routing display; an unfinished
task, unavailable task page, later activity interaction, or another UI error fails.
Native command output snapshots also allow one original-task reopen after a new VM reinstall
marker, only after validating the matching local receipt and absence of inference. The
command is never replayed; visible output is still required, and a second window loss fails.
Response assertions wait up to four minutes. The target model must have a unique display
label in the generated profile so another model cannot satisfy the selection check.
There are no whole-test retries.

Terminal receives only the required environment through an owner-only temporary
file, which the child deletes after reading. Raw logs stay in that private directory
with owner-only permissions until redacted. The probe has a 15-minute deadline;
the parent allows another 90 seconds for evidence capture and 30 seconds for startup.
On a parent timeout, it signals the probe first and allows up to 90 seconds for
final diagnostics before terminating the remaining process group. Cleanup errors
fail the run while still attempting to save sanitized logs and remove temporary
credentials. An always-run workflow step also stops Claude and Terminal. Artifacts contain only
sanitized diagnostics, installer provenance, UI snapshots, and screenshots, with
three-day retention. Configuration and credential files are never uploaded.

`tests/test_macos_cowork_harness.py` checks redaction, private log permissions, both
navigation layouts, missing task controls, bounded Accessibility retries, unambiguous
model labels, and rejection of partial, incorrect, or unfinished responses. Component
tests cover launch, cleanup, and evidence-write failures, plus graceful termination of
a real isolated subprocess.
These checks do not replace running the native macOS job.
