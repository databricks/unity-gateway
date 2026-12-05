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

Two additional macOS file-task legs select `system.ai.gpt-6-luna` and
`system.ai.glm-5-3-flash` through their numeric Desktop IDs. Each runs baseline inference
and reads a hidden file through the native UI, requiring completed inference and successful
file-read evidence. They use the existing Databricks Hosted time budget.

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

Every step below runs once per Claude model source on each OS:

| Source | `ug configure` | Target model | Windows lane | macOS lane |
|--------|----------------|--------------|--------------|------------|
| Databricks Hosted | no `--provider` | `system.ai.claude-haiku-4-5` | `cowork-inference-windows` | `cowork-inference-macos` |
| Anthropic MPS | `--provider main.ucode.dont_delete_ci_company_anthropic_mps` (staging) | `claude-haiku-4-5-20251001` | `cowork-inference-staging` | — |
| Anthropic MPS (legacy) | `--provider main.ucode.ci_e2e_anthropic_nonrelay_mps` | `claude-haiku-4-5-20251001` | — | `cowork-inference-macos` |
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
(EAI_AGAIN and EAI_NONAME) alongside the other transient transport failures. No protected macOS runner exists, so
macOS keeps the legacy non-relay service in the e2e workspace. The configuration check
requires the profile's `Databricks-Model-Provider-Service` header to equal the selected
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
   `mcp__web_search__web_search` tool. For this task only, Desktop's managed
   `disabledBuiltinTools` setting removes the competing native `WebSearch`; the original profile
   is restored after the app stops. Require a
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
   creation may already have succeeded. Persistent DNS failures still fail setup.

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
Each task selects and checks the target model the same way, has a five-minute response limit, and
stops Desktop before the next task. The skill is an ordinary user-authored plugin;
this does not verify Unity Catalog skill downloads or UG's downloaded-skill propagation.
On macOS, Desktop copies installed plugins into its native runtime directory. The test
identifies the copy by matching both the skill instructions and random reference-file bytes
against the installed fixture, then requires a Read of that exact runtime path. Evidence
stays pending until that copy exists; ambiguous copies fail. Both platforms build prompts and
the skill fixture from `task-fixture.json`. File-path comparisons remain case-sensitive on macOS.

## Smart Routing

Each platform runs one Smart Routing journey: enable routing, complete a simple delegated
inference task, disable routing, and complete another delegated task. Windows uses
`test-task.ps1 -Capability routing`, followed by `-RoutingDisabled`; the macOS file
leg uses `macos/terminal.py --capability routing-on`, followed by `routing-off`. Both select
Sonnet 4.6 as the parent through the native model picker and toggle routing through
installed `ug cowork-smart-routing` commands. Each phase restarts Desktop and retains
its own evidence directory; the macOS routing-on phase additionally checks off/on toggles
within the same task.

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
Code-tab, MCP services other than `system.ai.web_search`, file writes, and macOS Cowork VM readiness are
outside these tests.

## macOS

The `cowork-inference-macos` job runs the same inference, file-read, and skill journeys on a disposable
GitHub-hosted `macos-15-intel` runner. It has the same event guards and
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
snapshot as the enabled composer; recovery through Recents
fails on missing or duplicate titles, while native session-ID/checkpoint evidence still
determines whether the command or task completed in the intended conversation. Renamed
tasks are not guessed. Windows currently runs only independent new-task cases through its
own visible-control checks; it has no corresponding same-task restore path.
JSON snapshots preserve multiline control values. Controls wait for an enabled exact label;
individual Accessibility timeouts retry only within the current wait's remaining budget.
macOS restart handling follows the operation's delivery boundary:

| Stage | Recovery contract |
| --- | --- |
| Onboarding, navigation, model selection | Re-read visible state and repeat only these pre-task UI operations after a new VM reinstall marker. |
| Input preparation and Send readiness | Reopen the exact page, replace input using the existing native input path, and require its full value on that page before dispatch. New-task model/folder preparation is restored too, even when a restarted composer retains the full draft; exact folder paths are reselected and skipping a missing permission prompt requires a confirmed Allow receipt plus a dialog-free enabled composer and selected folder in the same snapshot. |
| Start/Send dispatch | Attempt once. A native transport error after a new restart marker leads to observation of the original nonce/session/checkpoint or local-command receipt, never a second click. |
| Pending/completed task and command output | Continue observing the original execution and reopen only an already-identified task page. Completion, model, routing, output and context assertions remain mandatory. |
| Routing activity and model cards | Restart only read-only activity navigation from the original page, preserve already-visible groups, then recheck the required cards. |
| Final diagnostics/cleanup | Preserve the existing best-effort capture behavior and cleanup failures; a late screenshot failure does not erase assertions already observed. |

Shared recovery tracks marker checkpoints across log rotation and consumes each new reinstall
marker once across the capability lifecycle. It clamps nested waits and native
transport to the owning deadline. Once a fresh marker authorizes reopening, classified transient
read/navigation failures may settle within the existing 120-second VM grace, capped by that
same owner deadline. The episode allowance is fixed and is not renewed by later markers. A new episode after successful
restoration needs a fresh marker; another distinct restart during reopening is tracked too. `phase-timing.jsonl` records fixed
`vm-recovery`, `vm-navigation-restart` and `submission-uncertain` events without input text.
Task results also report the number of successful UI reopens. Command receipt polling keeps its
60-second limit after the single dispatch attempt, still capped by the original owner deadline.
After a valid receipt, native observation/reopening uses the original fixed
probe budget; the 15-second output polling window starts after the first ready snapshot and
is never renewed during later recovery. Final readiness and complete-draft
verification bracket the snapshot with stable native PID reads before Send and share one check: a pre-submission marker is acknowledged only for the stable
checkpoint actually verified. Markers arriving during or after verification remain actionable.
Unmarked native inference snapshot timeouts can settle through read-only polls within the
original deadline, without navigation or another Start.

The first task-page identity is published only when its snapshot spans a stable restart
checkpoint. A restart during that read cannot promote an older conversation to the original task.
Missing/ambiguous original pages, unverifiable input, absent or invalid completion evidence,
unrelated errors and exhausted deadlines fail. A fresh Start whose window disappears before
its task page was identified cannot be safely mapped back to a conversation: its original
execution is still inspected, but the UI assertion fails rather than guessing a Recents entry.
Initial inference has a UI oracle and likewise fails when original context/delivery cannot be
proved. Ambiguous Allow delivery fails closed without another click, even if the permission
prompt remains visible or reappears. Initial gateway onboarding requires a successful Continue click;
an early task page or a restart marker alone cannot bypass it. These are transient-UI recovery rules, not a guarantee that every VM restart succeeds
or that a passed macOS test established VM readiness. Windows retains its separate VM-readiness
and UIAutomation checks.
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
