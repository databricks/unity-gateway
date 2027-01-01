# Integration tests

The macOS and Windows Codex Desktop jobs include a routing-enabled configure journey. Each must
complete a real child task, correlate the child's model with the router decision, and confirm the
parent completed on its configured model. Component and CLI-hook tests cover disabled routing,
explicit child models, and router failure. Live Desktop coverage does not test those bypass cases,
legacy hook migration, or manual opt-in with a missing legacy catalog. Component tests cover
legacy and interpreter hook migration, wildcard catalog filtering and uncatalogued source resolution,
catalog model IDs, the missing catalog and fallback validation. Wildcard Desktop routing has not
been tested live.

The same routing jobs run a personal opt-in journey: the workspace leaves routing off,
`ug chatgpt-desktop-smart-routing on` must trust only ug's hook in the pinned Codex's own
`hooks/list`, a Desktop launched afterwards must route a child, and `off` must leave the user's
hooks and trust record unchanged. `test_ug_codex_desktop_personal_hook_trust.py` checks the same
trust contract without Desktop in the Linux managed-smart lane.

`test_ug_codex_desktop_macos_session_commands` adds the complete in-session command journey
through the installed `ug chatgpt-desktop` launcher and real Accessibility composer/Send.
It requires native completed results for status, empty/populated logs and detail, repeated
on/off toggles, completed routed children before and after off, an explicit-model child
with no new decision while off, unchanged settings and parent model, and isolation when
switching between two chats. Logs must reproduce the native report exactly in a text fence.
It retains UI trees, native rollouts and UTC/thread/turn phase evidence. Local evidence-parser
and workflow checks do not establish a native pass or usage-table attribution; those need
the pinned macOS job and correlated usage rows.
`test_ug_codex_desktop_windows_session_commands` prepares the equivalent Windows journey
with the same strict assertions and zero functional reruns. This is local preparation:
publication and live Windows diagnosis remain parent-owned after review and retention
of the current macOS run evidence. Final acceptance requires both platforms to pass.
Its installed-MSIX runtime, public launcher handoff, UI Automation accessibility,
and visible `New chat`/`Back`/`Forward` controls require actual pinned Windows verification;
missing capabilities fail rather than guessing a shortcut or bypassing native operations.
After a native task completes, routing, history-ID and settings checks report
separate pytest subtest failures while later independent controls and chat
isolation continue. These failures still fail CI. Incomplete tasks or command
receipts stop the journey; no functional task is retried. A missing history ID
fails its prerequisite check, so the dependent detail lookup is not claimed.
The exact saved-settings comparison runs again after chat isolation, and this
journey disables pytest's functional rerun rather than replaying native prompts.
Thread lookup uses the first session metadata in each rollout, so parent history
copied into a native child fork cannot satisfy a lookup for the live parent.
Chat isolation navigates with the pinned app's visible Back/Forward buttons;
tab switching is a separate UI action. Each status check still requires a new
completed receipt from the expected native thread and its unchanged routing state.
The current pinned V2 runtime supplies protected child assignments. Component
checks preserve those messages while stamping bound child-state metadata, but
the router still requires readable assignment text and never routes from a task
label. The macOS routing assertion remains enforced; no native routing or usage
acceptance is established for this protected-message case.

The Smart Router debug preview has [native component coverage](../README.md).
No automated live integration test covers this preview. Native live acceptance
must verify answers and follow-ups, cancellation before capture and during inference,
an unchanged main session, and
capture/result delivery under the same feedback ID. Unsupported-client resume and
overlong-follow-up messages have native component coverage; live acceptance must
also inspect those messages on the relevant client build.
Storage recovery and command availability have native component coverage. Live
request validation must confirm that the diagnostic reply and reasoning budgets
stay within 4,096 tokens.

Smart Router demo and doctor have [component coverage](../README.md) only.
Live acceptance still requires real sign-in, recipe eligibility and model access,
paired task outcomes, router selections and correlated worker and reviewer usage.
Offline checks cannot establish actual spend or quality on customer workloads.
Dotted provider-source price-key isolation and old-cache refetch have component coverage;
no live price-cache migration journey has been run locally.

Managed Claude relay overlap has real subprocess/loopback component coverage in
`tests/test_managed_claude_relay.py` (relative to repository root). Two launcher
contexts join one helper; A/B tagged streaming requests preserve their own synthetic
subscription auth before and after A exits or is killed. Final release (including
last-wrapper kill), simultaneous joins, repeated shutdown/join handoffs, identity
mismatch, unrelated-port refusal, bounded credential-free ownership probes and
failed-bind recovery are covered. Subscription login is bypassed only in these
component wrapper processes; upstream responses and Databricks credentials are
synthetic. This does not establish live interactive Claude or native macOS/Windows
validation. Ordinary dynamic relay coverage remains in `test_agent_claude.py`.


Headless inactivity-policy and savings-accounting component coverage is described in
[the test index](../README.md).
No live waiting-policy CI journey is claimed.

The macOS Cowork harness submits a setup-only warm-up task to request VM startup,
then requires current-launch readiness before every actual test prompt. MCP tasks also
wait for a current-launch `web_search` connection before preparing or opening the test task.
The warm-up reply must finish before the first test starts; it does not count as test coverage.
Recognized native startup failures permit five launch attempts within a 1,500-second budget;
functional failures are never retried. Component coverage checks recovery, exhaustion,
cleanup failures, stale readiness, MCP gate ordering and onboarding appearing after a
transient task screen.
Each macOS source keeps one Desktop/VM alive across its separately reported checks,
with a readiness check before each task and at handoff. A completed task that fails its
assertion keeps a healthy session available to later checks while preserving its own failure.
Incomplete, missing, corrupt, dead or unhealthy saved state is stopped and replaced before the
current independent check starts; an already-started functional task is never replayed.
Follow-up commands must finish before the session counts as idle. Component cases cover those
paths, MCP checkpoint handoff, cleanup after
saved-state load failure and policy restoration only after confirmed shutdown. A real subprocess
check verifies process identity with launch arguments. Native repeated-run validation is pending.

Host lanes select Node, uv, and the Databricks CLI through `.github/actions/setup-test-tools`,
loaded from the workflow revision. The integration container installs the CLI in its image
because host tools do not enter containers.

Proxy request-validation and credential-confinement regressions live in
`../test_gateway_proxy_security.py`. They use synthetic credentials and mocked outbound
HTTP across shared relay, OTLP, and gateway-auth handlers. Node fetch's lone mode header is
accepted only for inference; other browser markers remain rejected. No live agent or
Desktop validation is claimed.

Component-only startup wait assertions are in [test_metrics.py](../test_metrics.py) and
[test_interactive_picker.py](../test_interactive_picker.py). The metrics checks simulate terminal
sudo with and without a password; they do not exercise a live sudo policy.

Unit fixture teardown is covered by the root report-only environment/Mock leak guard and `../test_fixture_isolation.py` subprocess checks, including arbitrary environment keys and absent/empty/set bearer baselines. The shared product-selector fixture also isolates direct preset writes to the prompt-route flag in Codex launch tests. These use synthetic credentials. This standalone live suite runs with `--confcutdir` and does not load the root guard; these checks do not establish live authentication coverage.

Managed-default Cowork activation has component coverage in `../test_cowork_routing.py`:
the saved Claude policy enables plugin generation and routing without an enable command;
policy refresh and explicit workspace overrides are checked. Configure-switch regressions
check A-off → B-managed-on and A-on → B-explicit-off, persistence and round trips, also
for workspace IDs sharing one host. A live Desktop journey for this configure-time
activation path has not been run.
Generated static/schema profiles keep numeric custom Claude aliases eligible while excluding
custom GPT services. Router requests and hook results preserve encoded IDs. Public
on/repeated-on/status/off controls cover custom-only and mixed custom/hosted inventories.
Native Desktop routing through custom services remains unverified.
Its component configure journey generates the actual plugin and checks retained hooks after
MCP/skill refresh failures. Runtime host/selector/profile mismatches must stop before auth.
Startup failures keep orchestration disabled until validation succeeds, without caching a
permanent failure. Native-host cases cover readable alias labels with unchanged spawn IDs.
Profile-edit component coverage replaces generated candidates, labels and source headers
from the active Desktop profile, validates changes before child selection, and preserves
explicit off. Prompt/compaction hooks suppress stale orchestration without network calls.
Empty, rejected and timed-out inventories stay off after profile restoration; explicit on
or a new session can validate again. Automatic recovery is outside this change.
Explicit on authentication failures leave persisted controls off for OAuth and PAT;
child routing stays disabled until a later explicit on succeeds.
These are controlled component/native-host checks; live Desktop/gateway verification is pending.
The macOS card assertion waits for asynchronous rendering while retaining per-child card counts;
configure component fixtures do not depend on a globally installed `ug` executable.
The existing HTTP recorder now pairs routing requests/responses in the delayed-upstream
component test; live Desktop traffic recording and downstream usage remain separate verification.

Python supplies decoded JSON display names to the Claude Code logs pane.
Component cases preserve raw IDs and history while native pane cases check display fields,
colliding labels and compatibility with older JSON responses. Desktop Markdown continues
using recorded profile labels. These checks do not establish live Desktop UI coverage.

Cowork logs have local reader and native command coverage for overview/detail, session
isolation, history after off and rejected arguments. Native process checks correlate
populated list/detail output with recorded child decisions and require zero model
turns for logs. Host checks cover reader errors, timeouts and truncated output;
component checks exercise the generated reader argv. The macOS session journey also
requires visible list/detail output after each toggle,
with zero model turns. This journey passed on Intel macOS / Desktop 7.37095.0 in
[run 46897491577](https://github.com/databricks/unity-gateway/actions/runs/46897491577),
including visible logs while off and after re-enabling routing.
That run used boxed text. Current Markdown tables and detail fields have reader/native-host
coverage, including rendering recorded Markdown/math punctuation literally and omitting internal validation diagnostics;
fresh Desktop UI verification of the new presentation is pending. macOS local-command checks
decode HTML entities in the Markdown transcript before comparing visible text. Component
regressions cover escaped context hints and model punctuation in both native transcript formats,
including rejection of wrong models and unexpected inference; they are not live Desktop tests.
The macOS toggle journey expects recorded readable labels in detail output and falls back
to decoded model IDs for older records. Component regressions accept these labels in both
native transcript formats and reject missing or wrong labels. Live Desktop verification
of this assertion change remains pending.
Component coverage verifies bounded prompt previews in Cowork list and detail views,
with the same preview-only history and JSON details as Claude Code and Codex.

Cowork session controls have component coverage for on/off/on, session isolation and
immutable attribution per main turn and child, including resume. A small-capacity cache
regression checks that verdict eviction preserves explicit task controls and subsequent
child-routing behavior; it does not run live Desktop inference. Component checks also
cover a status write overlapping CLI disable and invalid controls disabling both routing
and recipe attribution. The native process check
asserts actual parent and fresh-child Messages bodies across on/off/on against controlled
upstream responses, including the parent continuation after each child, and correlates usage
with priced reports and restored snapshots. Native-host tests cover snapshot concurrency;
the Cowork usage workspace guard and cold-fetch deadline have no unit coverage.
The macOS routing-on task runs same-task off/on commands and checks a complete priced report after
delegation, but not a Desktop restart. Checkpoints exclude earlier turns while still rejecting
any new routing decision during the off phase. Usage-table correlation is performed separately against the live workspace,
distinguishing primary model requests from auxiliary calls sharing their request IDs.

Every prepared macOS/Windows task prefixes its fixture prompt with a fresh nonce and records
the full prompt in `task.json`. The shared evidence reader matches that native user prompt;
recent metadata writes cannot select an older task with a different nonce. The existing mtime
candidate filter remains, without native prompt timestamp requirements. Component checks cover
stale rejection and fresh pending/completed sessions, not a new native Desktop pass.

The macOS Cowork harness binds follow-up prompts and commands to the completed task's
page before typing. All initial macOS Cowork input requires the new-task AXWebArea;
follow-ups focus the original task, type or paste the input, then submit once with Return.
Shared routing jobs install the plugin after native onboarding, then reopen Desktop
before warming the VM so its command catalog includes the plugin. Component checks
cover setup before VM work, cleanup on setup failure, and reuse across later checks.
Same-task recovery refuses duplicate Recents titles. Component checks cover returning through
Recents and failure before input if the original task is unavailable or ambiguous. An exact
window/process matcher distinguishes kinds, covers bare and AX-annotated errors, and rejects
unrelated errors. This does not establish fresh macOS UI coverage.

Claude Desktop's shared macOS and Windows CI installers disable automatic updates through
the documented managed policy before any launch, preserving other policy values and
requiring successful readback. This covers every existing baseline/file/skill/MCP/routing
lane, including staging and cache hits. Component checks exercise policy writes and failure
handling; workflow contracts check setup before launch. In [run 47450786025](https://github.com/databricks/unity-gateway/actions/runs/47450786025),
native macOS and Windows logs confirmed `Auto-updates disabled by enterprise policy`.
The run used cached archives/MSIX; the macOS verified installed-app cache-hit path
has ordering coverage but still needs native verification.

Cowork native stream display has component coverage for independent child labels,
parent-context fallback after a confirmed child launch, local display traces,
permission-review guards, denied calls, failed selections and unchanged assignments.
The server-review header expectation requires task and model only, with no routing reason.
The macOS probe requires each selected model in a routed activity label, accepting
the shortened model name without `system.ai.` and requiring no reason. This is additional to
child-model, completion and disabled-control assertions. Native display
validation passed on Intel macOS 15.7.9 / Desktop 4.23118.0:
[run 46646653513](https://github.com/databricks/unity-gateway/actions/runs/46646653513).
Desktop 7.37095.0 / agent 2.1.331 on Intel macOS 15.7.9 passed model-only labels
and same-task on/off/on with completed hidden-file work in [run 46897491577](https://github.com/databricks/unity-gateway/actions/runs/46897491577).
Windows and Apple Silicon validation of this session-control path remain pending.

The Windows Cowork hosted-model lane runs one on-then-off journey using
`test-task.ps1 -Capability routing` followed by `-RoutingDisabled`, with Sonnet 4.6
selected through the native picker as the parent for both tasks. The picker scrolls
offscreen model options into view before activation. Setup enables/disables routing through the installed
`ug cowork-smart-routing` command, and tasks run through the real Desktop UI. The parent
delegates a simple greeting; the parent and child must complete inference, but no particular
answer or file read is required. Enabled evidence correlates each recorded classifier decision's
assignment digest and tool-use ID with native completion receipts and child transcript models;
the parent model stays unchanged. Explicitly failed or incomplete extra delegations cannot
supply proof and do not invalidate a successful child; every decision still requires a valid
assignment and offered model, and completed children retain all model/result checks. Pending
results retain child transcript paths and routing history for timeout artifacts. macOS activity
capture tolerates partial transcript records. The disabled phase requires the same completed task
with no routing decision or UG routing role
in either the call or native receipt. Artifacts retain parent/child transcripts,
decision details, UI snapshots and configuration output. The macOS hosted-model routing-on
and routing-off legs each bootstrap a native account, configure routing, then restart Desktop
and select Sonnet 4.6. The off leg runs the on then off configuration commands before its
second launch; the live on and off checks are on separate runners. The routing-on leg also
verifies off/on within the same task without a restart. Each new leg retains the existing
per-job budget, so splitting adds bootstrap work and increases aggregate permitted CI time.
Wait conditions, elapsed time and redacted observations appear in CI logs and
`wait-state.json`; pending session details and failed toggle-phase results remain in evidence.
Recent Desktop logs are captured for routing failures too; unreadable logs do not fail a task.
Window lookup errors also retain bounded operation, timestamp and AX status metadata, with no UI
text. A native empty-window event was captured in [CI](https://github.com/databricks/unity-gateway/actions/runs/47527098577);
native AX-error capture remains unverified. Upload remains `if: always()`; these diagnostics do
not retry tasks or extend deadlines.
The shared macOS UI helper accepts a stale Show sidebar AXPress (`-25202`) only when
an enabled Hide sidebar button proves expansion, without replaying the press. Both
onboarding and new-task component checks cover this transition and fatal negative
controls; native recovery remains unverified.
Folder selection handles the recent-folder menu with the existing macOS pointer driver,
selecting an exact matching path or opening the native dialog for another folder.
Native on/off verification passed
on macOS 15.7.9 Intel with Desktop 4.23118.0 and embedded agent 2.1.317:
[run 46544975523](https://github.com/databricks/unity-gateway/actions/runs/46544975523).
Both modes returned exact hidden file values; enabled children matched the classifier
selection, the parent stayed on Sonnet 4.6, and disabled routing produced no decisions.
The later 30-second deadline and safe fallback diagnostics have component coverage in
`../test_cowork_routing.py`, including an actual HTTP response after 11 seconds; the
native run above predates that follow-up. Apple Silicon retesting remains pending.
CLI controls leave model eligibility validation to Desktop sessions. Component checks cover
on/repeated-on/status/off in one journey without downloaded skills, connectors, routing
authentication or validation, for single and multiple candidates. Agent/Task × Haiku/Sonnet
component checks also preserve assignments and verify recorded selections. Desktop silently
keeps normal delegation when no model is selected.
Session checks require rejected lists and timeouts to suppress prompt/compaction orchestration
using the cached verdict while another valid session stays active. These checks do not
establish a new live Desktop run.
Unlike the CLI's forwarding-recorder journeys, Cowork checks native transcripts, receipts
and routing logs; it does not currently record HTTP response statuses or recipe metadata.

Relayed Claude smart-routing launcher coverage is currently component-level in
`../test_claude_smart_routing_v2.py`: first-prompt, print-mode, and subagent routing,
provider/static catalogs, subscription credentials, and proxy cleanup/fallback.
The three modes use a provider catalog, with one additional subagent case for the static list.
These component cases stub executable lookup and process creation; they do not require an
installed Claude binary on Windows. Native executable resolution has separate component coverage.
The setup-fallback regression uses a real local listener to verify reuse and port release,
plus preservation of server-side search and unrelated permission denies,
with a stubbed native child and no upstream inference.
`test_ug_claude_relayed.py` also covers a managed static catalog containing the existing
subscription-relay MPS (Haiku 5.5) and `system.ai.glm-5-3-flash`: startup validation must accept
both models with HTTP 200 and `is_supported: true`, with the exchange recorded. Both must appear in the real `/model`
picker before a routed child and its parent complete a hidden-file task. Recorded router
requests must offer both models, every selection must belong to that catalog, and inference
must receive nonempty HTTP 200 responses. Proxy evidence verifies subscription-relay auth.
The expected relay target comes from the fixture rather than the discovery override. Router
assertions check every request mentioning the task's filename and its paired response.
This `managed_fixture` case carries `claude_relay` and runs in the existing blocking Full
journeys lane on the live CI workspace, where the relay MPS and OAuth credential already exist;
it is excluded from the other workspace's Managed config lane.

Startup compatibility validation has component coverage in `../test_route_validation.py`,
the smart-routing launch tests, and the native Claude mod suite. They control the validation
response or transport. CUJ 4 adds one live supported journey for Claude and one for Codex: with
the published model list, ug sends one recorded routes:validate request with that agent's route
options, the Gateway answers with HTTP 200 and `is_supported: true`, and Smart Router shows ON
without the unsupported warning (Claude's band and hint row, Codex's footer). The Claude and Codex
back-on TUI journeys in `test_ug_smart_routing_hooks.py` also check the validate request that
turning routing on sends:
exactly one, answered with HTTP 200 and `is_supported: true`.
CUJ 4's Claude Auto preset journey checks the same startup request and response, and that
switching to a manual model and choosing Auto again sends no second validate request.
No live unsupported or classifier journey is claimed.

Savings price-refresh component tests in `../test_codex_savings.py`,
`../test_smart_routing_pricing.py`, and `../test_smart_router_demo_gateway.py` cover
source-owned rates, equivalent response spellings, missing answers, and outage cache behavior.
They do not establish live endpoint-rate availability.

The Codex footer has offline protocol, process-isolation, and launcher coverage in
`../test_codex_statusline.py` and `../test_codex_smart_routing_v2.py`. Those component
checks cover green ON/gray OFF badges, nullable snapshots, selected Git branches,
Python's `-P` provider launch flag, and terminal config isolation. Native checks must
verify badge colors and ON/OFF text; OFF stays visible, matching Claude's persistent hint. See the
[footer validation steps](../../docs/codex-smart-router-statusline.md). A native
footer or resource read alone does not establish gateway inference or routed-child
coverage. The TUI harness recognizes both the older prompt layout and Codex 0.174.0's
input divider, while still requiring the model/directory footer before sending input.
Windows native footer rendering remains untested.

Component checks preserve routing feature overrides when the remote TUI forwards
its footer configuration to the app-server. Live validation must still confirm a
completed child task with a correlated routing decision, not only the ON badge.

Routing CI pins stable Codex 0.171.0. Component checks in `../test_agent_codex.py`,
`../test_codex_smart_routing_v2.py`, and `../test_cli.py` cover the required version,
explicit/managed upgrades, refusal/failure, and routing disable. The managed-default
journey on older clients declines the upgrade and requires the same launch to warn
and complete native child work without routing or an extra flag. The app-server protocol
journey retains its known-old-client fallback without an interactive prompt.

Desktop-safe numeric alias component coverage is described in `../README.md`. It retains
a fixed Desktop inventory with live discovery disabled, preserving Claude names and locally
encoding only non-Claude `system.ai.*` IDs outside provider catalogs, without an alias-version
header. Static custom services retain advertised legacy aliases or their original raw-ID
fallback. Discovery and provider IDs keep their existing behavior. GPT context hints on hosted models remain
outside the numeric payload; GPT-OSS gains no inferred `[1m]`. Native context-window
recognition still needs validation. CUJ1 requires `prefer1m: true` on its hinted GPT entries;
component checks also require it in local profiles and MDM policy. Native verification that
Desktop shows a single 1M picker row remains outstanding. Native GPT/OSS inference and parent/child
model correlation require the real Desktop runner checks; component passes do not establish them.
Cowork selection evidence follows the CLI hook contract in `test_ug_smart_routing_hooks.py`:
UG's recorded `requested_model` must equal `selected_model`, with a matching completed native
receipt. All explicit tasks, routing parents and routed children use the same response-keyword
and catalog-variant guard, including dated/provider-prefixed Claude replies. No model-specific
constants or branches remain. Missing/unreadable explicit-task catalogs fail clearly. Component
checks cover both profile layouts, completed replies, correlated tool results and errors; they
do not establish new live coverage.

CUJ7's `test_ug_claude_saved_provider_smart_routing` and
`test_ug_codex_saved_provider_smart_routing` configure a saved provider in the unmanaged
workspace and launch the native TUI with `--enable-smart-routing`. They require a completed
child file task and parent reply, provider headers on routing and inference, an offered
selection with a paired HTTP 200, and native routing evidence. The shared Anthropic and OpenAI
fixtures have small catalogs; allow-all startup and catalogs over 128 entries remain local staging
validation, not automated CUJ coverage. These cases do not exercise resume or explicit-model
overrides. Collection alone does not establish a live pass.

Auto picker coverage lives in the read-only workspace CUJs 4 and 7. CUJ4 includes
Codex's native Auto selection, explicit reasoning-effort choice, and a completed
main-model task with the chosen effort on the wire. Offline Auto cancellation, mode-switch,
feedback, and rollback cases use `../test_codex_metadata.py`'s interposer harness, not a
real TUI or gateway. See the
[coverage and remaining gaps](../README.md); no Auto managed-config fixture is used.
The configure-time managed-routing and exact Auto-version matrix has component coverage in
`../test_agent_claude.py`; live configure-to-launch validation remains a gap.

CUJ7 reconfigures with the Auto version before its personal Auto launch. Component tests
in `../test_cli.py` verify that this launch does not reinstall a shared replacement picker
after reconfigure removes UG's ordinary discovery picker. Ordinary launches, other versions,
an internal Auto flag alone, routing disabled, and print mode keep their existing catalog path.
The live journey retains saved-model restart, successful inference, and no-router assertions.

Comment-triggered `/integration-test <sha>` runs require the full 40-character reviewed SHA
to exactly match the current PR head, member authorization, and a successful shared
Security Scan for the same pinned PR commit before CI secrets are supplied.
For fork PRs, authorization also requires GitHub's repository `pushed_at` to precede the
comment's `created_at`. A push to any fork branch, equal timestamps, missing or malformed
times, and API failures refuse the run. Same-repo reruns do not use this repository-wide check.
The timestamp cases run the real Bash with synthetic GitHub CLI responses.
`../test_integration_secrets.py` checks that the fork caller passes only the integration
suite's 13 used secret entries and that integration passes only four to Cowork. It also
checks reusable-workflow declarations. This does not validate credential permissions or expiry.
The scanner recognizes the forwarded Codex OAuth token name. Budget-secret checks keep
runner-job environment assertions separate from reusable-workflow secret maps.
The gate verifies that the scan came from main's `workflow_run` producer for the matching CI request. The gate, runner
selection and failure-reporting component tests are documented in the [main test guide](../README.md).
The guide also covers trusted PR authors' event-based polling bypass, which does not apply to comments.
These checks do not exercise live GitHub comment delivery, event/API freshness or credentialed runs.

Custom Codex service metadata is currently covered by the component tests listed in the
[main test guide](../README.md): destination resolution, credential selection, unchanged request
IDs, native and intersected reasoning metadata, incompatible-route errors, and unreadable-route warnings. Manual live validation
on 2026-11-18 used a separate arclet, `eng-ml-inference`, Codex 0.169.0, and an opaque
pay-per-token service targeting GPT-6 Luna. Public configure generated a `medium` default,
then `ug codex exec` completed a shell file read and returned its hidden value without an effort
override. Admin CodingAgentConfig input used the existing fixture hook; destination lookup and
inference were live. This was a manual headless check, not an automated or interactive journey.
A forwarding recorder confirmed the full service ID, `medium` effort, and HTTP 200 responses.
The opaque service was also tested with 50/50 GPT-6 Luna and GPT-6.1 Sol destinations; the shared
catalog passed native validation and completed the same task with recorded `medium` requests.
External services and provisioned endpoints have no new live coverage.
Region- and provider-prefixed GPT destination and fallback metadata have component coverage only;
the prefix normalization has not been validated through live inference.
All system-service destinations (and their translated native GPT IDs) have offline alias
coverage in `../test_codex_catalog.py`, including a GPT-6 Luna service with a GPT-5.6 Luna
fallback. The first alias copies service metadata; additional aliases use known native
destination metadata or fall back to the service metadata. Tests cover primary/error/budget
order, inactive/non-system exclusions, visible/first-service precedence, independent copies,
and bundled menu retention without duplicates. Alias-based tool search has no new live
Codex inference coverage; configure-scope write behavior is unchanged.
Dotted Bedrock GPT IDs and provider-qualified targets are included in those component checks,
with native context/reasoning metadata and unchanged request IDs, with or without dotted
model versions. Regional `openai` prefixes are interpreted as provider IDs. Other
three-part custom services, including GPT-named ones with or without dotted
versions, retain generic defaults until destination lookup. Live Bedrock validation is pending.
Component checks also preserve distinct saved provider routes in unscoped native menus.

`../test_agent_codex.py::TestCodexManagedConfig` covers managed catalog backup and rollback with
real backup/revert logic and temporary-file privileged writers: a second user's configure/revert,
failed TOML updates, failed rollback/revert, and later catalog edits. These component checks do not
exercise live sudo or Codex startup.

The macOS Jamf npm-provisioning path has component coverage in
`../test_macos_provision.py`, and the Linux script in `../test_linux_provision.py`, using
redirected paths and stubbed installers. A real Jamf policy
run, npm agent installation and standard-user launch remain manual validation steps; these
component checks are not integration coverage.

`../test_security_scan.py` covers scanner policy and parsing with inert fixtures. Bash
cases target the Linux scanner and do not run on Windows; Python parser checks run on both.
`../test_security_scan_request.py` checks CI metadata refresh when the requested event carries
the PR title, lookup failures, and preserved PR identity checks with controlled API responses,
not live webhook delivery.

`../test_databricks.py::TestGetDatabricksProfiles` covers metadata-only profile
discovery, implicit PAT classification, and the separate selected-workspace authentication check at controlled
subprocess boundaries. Unrelated-profile network isolation and startup latency are
not currently measured by a live integration journey.

`test_ug_codex_routing_metadata.py` drives installed UG and native Codex through
empty-tree off/on transitions, a repeated-state no-op, and a busy child spanning an
off toggle. Native transcripts and exclusive file receipts verify old-child identity
and process continuity, new sibling/grandchild off markers, cross-branch delivery, and
follow-up to the original child. Each transition requires exactly one successful CLI
execution, all turns must finish without interruption, and root history must contain
only submitted user prompts. Main metadata stays unchanged during the toggle turn
and changes on the next user turn. Timing assertions require a single persisted
root and match its thread ID, excluding native temporary threads used for titles.
The repeated-on journey checks the controls contents before native exit, since
the launcher removes its temporary session files during shutdown.
Windows uses UG's installed Python and native
approval dialogs, preserving the sandbox.
Toggle approvals accept only the requested command or its exact environment-variable guard
on POSIX and PowerShell (early exit or else branch); extra commands and non-local execution
remain rejected.
PowerShell guard matching recognizes the fixed `-not` and `IsNullOrWhiteSpace` checks
of both session variables, a literal missing-variable message with or without `Write-Output`,
and ConPTY's replacement selection marker. Component
tests reject extra commands, substitutions, other variables, and different conditions.
The busy child's full assignment is an ordinary input file so the parent only passes
its absolute path. Gate and value paths are absolute too, preserving access if a child
changes directories. The follow-up asks for a new receipt and identifies the old answer.
The gate command is a fenced PowerShell or POSIX shell snippet, separate from prose,
and the child must wait for its successful completion before proceeding.
Assertions still require every native child, message delivery, and completed answer.

Select with `--codex-version 0.167.2 -- -k routing_toggle`; the explicit
`--smart-router-name` input records and forwards the recipe.
These journeys do not intercept inference or establish exact HTTP metadata/usage-table
ingestion. Silent controls-read failure, bounded retry, later-turn recovery, and
evidence-parser boundaries have separate
[component coverage](../README.md); live journeys do not induce file-access failures.

Subagent calculation journeys use short native task names. Claude calculations request
fresh `general-purpose` agents because native forks inherit their model and bypass routing.
The existing UI, live routing decision, selected model, and parent/child answer assertions
still require real routed work. Offline evidence checks
reject mistyped markers and wrong results in either the parent or child answer.
These checks do not establish the live model's copying-error rate.

Smart-routed Codex launches expose native collaboration tools through code mode in a
session-owned catalog, retaining native protocols and the original user catalog.
The native v2 assignment journey starts with code-mode tools disabled in that catalog
and requires the full assignment at the hook and child, its audited digest, and actual
completion on the selected model in that same child's session; a different retry child
cannot satisfy the model check. A request recorder pairs every routing request with
its HTTP 200 response and decision, including native retries. Saved and split-option
launches cover the native journey. Its managed-fixture variant covers `--model=VALUE`
with an offered model and runs only in the managed CI lane. It uses the static catalog
created by `ug configure`, asserts that its native metadata permits code-mode exposure,
and verifies that native routing completes without rewriting the managed catalog.
Missing or encrypted assignments cannot produce a label-based routing decision. Toggle
evidence accepts the exact guard rejection of a duplicate off call only after a
successful off result; it still rejects an initial denial or any other failed call.

File-read tasks use six-character hidden values. Offline Copilot evidence checks
reject truncated final answers and tool-result echoes; they do not measure live copying reliability.

Windows global Desktop publication has component coverage in
`../test_desktop_mdm_windows.py`. Registry/ACL boundaries are simulated there; those tests
do not establish native global OAuth, connector deduplication, or UI lifecycle coverage.
The native Windows accessibility experiments remain on a separate test branch. Workspace
skill delivery is deferred from the Windows global implementation.

Smart Router preserves the parent's native streamed response, including its synthesis
of subagent results. It does not inject an animal-labeled answer or replace parent prose.
Native component checks cover original text/thinking chunks, tool calls, errors,
foreground/background completion, and selected-model pinning through child continuations.
The launch receipt supplies selected and launched model identities without changing
inputs already reviewed by auto mode. These are controlled-provider checks, not live
router or model-quality measurements. Guidance identifies the launched model without
unsolicited comparisons with the requested model; comparisons remain available when asked.
Native registration checks cover model-catalog guidance in routing-only and orchestration
modes, retained host Usage notes, and unchanged descriptions when routing is off.
The logs-pane component tests group rendering/background refresh, reader failures
including truncated output, missing configuration, launch gating, and bounded list labels for
long model names with complete names in the detail. Their controlled reader does not establish
live pane coverage; exact styling and missing-width fallback are not asserted.
The pending-reader cases check that turn completion/status cleanup and subagent startup are
nonblocking, parallel spawns queue refreshes, and resumed/denied spawns or closed panes do not
trigger reads. Missing/unreadable log behavior is covered through the CLI tests; the redundant
direct-reader case and UUID failure injection were removed.

Windows and macOS Cowork desktop coverage, installation detection, and required
integration gating are documented in the [main test guide](../README.md). Both platforms'
routing tasks use delegated inference without a file or a fixed answer.
`../test_macos_cowork_harness.py` separately covers bounded Accessibility retries,
ambiguous model labels, private logs, explicit expected-model forwarding through Terminal,
and launch/timeout/cleanup/evidence-write failures. Forwarding checks cover present and absent
model expectations while excluding unrelated secrets.
Malformed UTF-8 in diagnostic transcript copies does not lose the result report; UI and
session capture errors remain separate. Shared transcript-parser component tests reject
malformed tool inputs, paths, and IDs without crashing or accepting invalid evidence.
Navigation checks cover both Cowork and Claude task layouts, sidebar auto-opening,
and failure when any required task control is missing. Completed task routing-live and response
snapshots recover once after a recorded VM reinstall without resubmitting; pending tasks and unrelated UI
errors remain failures.
Those component tests control native boundaries and use an isolated subprocess for
termination checks; they do not replace the native desktop inference jobs. Cleanup checks
cover denied signals for vanished/zombie-only groups, rejection of live members, and
fail-closed process inspection without changing a failed probe into a pass.

The native Windows Cowork job runs inference, a selected-folder file read, and local
plugin skill execution sequentially. After successful inference, its skill case runs
even if the file case fails. The native macOS job covers Databricks Hosted and Anthropic
relay MPS; direct Anthropic MPS coverage stays on Windows staging. Each macOS model source
runs its capability checks sequentially after inference. Inference completes first-launch
onboarding on each runner and creates the account directory
needed by the skill task. Each leg keeps signed Desktop verification, isolated evidence,
PAT revocation, and the existing blocking source budget. PAT creation retries only DNS
resolution failures, at most three attempts; ambiguous request/response failures remain
fatal. Component checks cover recovery/exhaustion, not a live resolver outage. Workflow contracts are local
checks, not live macOS validation.
The file and MCP legs keep Desktop open between inference and the capability task, with
separate results and evidence. The MCP leg applies its temporary search policy before
the first launch and restores it after Desktop exits. Skill and global routing checks
still need a native account before their plugin changes, then start Desktop afresh.
The file/skill assertions require real native tool results and completed answers;
UC skill downloads remain uncovered. All capability checks remain blocking. The job
budget includes task timeouts and artifact collection; CLI stderr is logged separately
from JSON, and transcript rotation does not abort evidence polling.

Provider target component tests filter Claude targets by Messages API metadata across
Anthropic, Bedrock, Mantle, Foundry, and custom providers, and Codex targets by Responses API
metadata across OpenAI, Azure OpenAI, Foundry, Bedrock, Mantle, and custom providers. They
preserve multiple custom deployment names and cover provider-picker exclusion, the generic
empty-target error, `allow_all_targets` bypass, and custom Claude defaults through
configuration and launch with explicit overrides. Other tools retain existing filtering.
Opaque deployment names such as `team-coding` have component coverage only; the custom-provider
live journeys below use vendor model IDs.

The managed Codex MCP journey checks its OS-managed native HTTP entry, exact
service/resource URL, pinned Codex OAuth client, and absence of a user-scope copy.
It replaces the obsolete stdio-only expectation; this checks configuration, not live login.

Native mod component tests in `../native_claude/test_mod.py` cover 102 distinct animal names
before numbered reuse, stable names during routing and in parallel cards, and unchanged
execution inputs and row controls. They cover a lone call's decision under its Agent row,
and parallel calls as cards above the parent's next reply in call order.
The same suite exercises GPT cache-boundary rewriting through the real Claude engine
against a controlled HTTP endpoint. Naturally generated parent, ordinary-child and routed-child
requests exercise automatic activation for GPT models beyond Terra/Sol. Separate explicit Messages
fixtures retain cache-marker and pass-through controls without starting a gateway proxy. This is component coverage; live cache reuse and benchmark savings are not measured.
`../test_gateway_proxy.py` covers concurrent 401/403 refresh sharing and retry
behavior with controlled authentication and transport boundaries. The local-socket
proxy suite also covers refresh/retry wiring; these checks do not establish live
provider latency or token renewal behavior. The existing organization mod's shared-context coverage reads
Claude's effective language and adds context only in routed sessions, without a language proxy. It checks
English, Chinese, unset and excluded user settings while retaining Auto Mode approvals,
denials and the routed model. Generated-language compliance remains a live-model check:
inspect child replies and native progress summaries with foreign-language source files
and explicit translation requests. A native same-session settings reload check separately
verifies that parent requests receive the changed preference without repeated instructions.

`../test_configure_managed_writes.py` covers `ug revert` output after Claude/Codex managed-file
deletion fails, its nonzero exit, and retention of the file, backup, and ug state. These component
tests simulate privileged deletion failure; native OS permissions and live sudo are not exercised.
The same component suite covers an existing file without a UG backup record, including one that
blocks Claude relay setup: revert names the retained file and advises manual cleanup, with existing
exit status and state cleanup preserved. Absent/unsupported paths, inspection failures, and tracked
baseline restoration are covered separately. These checks do not exercise a live relay MPS.

Native mod component tests in `../native_claude/test_mod.py` cover a lone call's decision under
its Agent row, parallel calls as cards above the parent's next reply in call order, calls
still routing waiting for a later reply, distinct
IDs for identical tasks, pending row and turn-spinner routing timers, and disabled/failed routing. These are not live
parallel-agent TUI or gateway checks.
The native component suite also covers child-ID-to-animal-name recording without changing
spawn inputs. `../test_claude_mod.py` checks the generated bottom-bar command and its
fallback to native rows. Neither is a live interactive bottom-bar check.

Native hint-row component tests also cover ` · N subagents running` from Claude's agent
list, excluding inactive statuses, singular wording, preservation of other hint text,
background work after the parent turn ends, routing toggles, and hiding the count at zero.
The one-second refresh updates a mounted row without another prompt and avoids redraws
when the count is unchanged.
The running count has no live TUI coverage.

`../test_claude_routing.py` and `../test_claude_smart_routing_v2.py` cover preserving
the original model selector, agent type and tool-call ID in local routing records,
including null omitted selectors. They do not verify inherited model resolution,
actual execution or a remote metrics export.

`test_ug_smart_routing_hooks.py::test_smart_router_claude_resumes_same_subagent_with_send_message`
checks live continuation with orchestration enabled on Claude 2.1.314+: Agent/Task calls
for one byte-identical task (a redundant identical re-spawn while waiting for the first
child's completion notification is tolerated, run 42721826953), a `SendMessage` addressed
by ID or name whose native result resolves to one of those pre-existing children's IDs,
and two completed hidden file tasks in the resumed child's transcript, both reaching
the parent as native child-ID peer messages or parent assistant answers. The parent need
not restate the values: its fabricated answers remain in the session artifacts
(Windows job 129537991866). Offline checks reject prompt and tool-input echoes, missing
deliveries, and wrong-child or unrelated parent peer messages. Continuation checks use
only parent calls/results, allowing the child to reply through SendMessage. A
differently tasked spawn, a second child session or Agent/Task call during the follow-up
phase, or a follow-up resumed child that was not spawned before it fails the test.
Select it through the runner with `--claude-version 2.1.323` and
`-- -k test_smart_router_claude_resumes_same_subagent_with_send_message`.
Offline evidence checks accept both recipient forms and reject a missing recipient,
a wrong resumed child, a failed send, or a missing/crossed tool result.

`../test_agent_claude.py` covers relayed argv construction and settings merging: credential blanks
override caller values while preferences survive, normal launches remain unchanged, and managed
settings conflicts remain rejected. User scope and MCP are left to native loading unless the caller
selects sources. Subscription-status argv uses credential and provider blanks; process OAuth is
pinned in private launch settings.
These component checks do not establish native or live subscription/gateway behavior. `../native_claude/test_credentials.py` also tests native user hooks,
skills, MCP, scope exclusion, headless OAuth pinning and credential isolation through a local relay
and simulated upstream;
CI is configured for Claude 2.1.323 and 2.1.325. It does not test a live gateway or browser OAuth.

`../test_claude_launch_settings.py` covers oversized Windows Claude launch
settings with controlled process boundaries: UTF-16 command length, merged
settings, literal prompts, temporary-file lifetime and cleanup, launch failures,
proxy cleanup, and simultaneous launches. Real Python children verify that the
settings file can be read for large catalogs and non-BMP prompts. Short Windows
commands and POSIX argv are preserved. This does not establish a live Windows
Claude/Bedrock pass; `test_ug_claude_headless_allow_all_bedrock_provider` remains
the existing real-provider journey in the full Claude Windows lane.

The spend-status client's workspace authentication, optional percentage handling,
pagination, validation, and failure propagation are covered by component tests in
`../test_budget.py`, importing the client from `src/ucode/budget.py`.
Account-authentication checks are replaced by assertions that
the client reuses the workspace token without starting CLI auth. These checks do not
establish live workspace, sign-in, or CLI output coverage.
Client component tests also preserve unknown nonempty scope/period strings without
losing known limits, and reject malformed enum types and invalid/negative/nonfinite
amounts. Zero and fractional decimal strings remain valid. Explicit nulls in
percent consumed, spend, and threshold are treated like missing optional fields,
individually or together, without discarding valid statuses. Redundant client error
variants are reduced to one opaque passthrough case; later-page failure checks remain.

MCP/Skills browsing has component coverage in `tests/test_catalog_browsing.py`
(repository-relative path): paginated BASIC metadata, streamed rows, missing metadata,
UTC dates, keyboard selection/filtering/cancellation, loader cancellation, and rendered
80×24/40×12 table rendering and detail scrolling. Status coverage distinguishes selection
from configuration/installation, protects read-only managed MCP rows, and checks Skills
attribution against source identity, target directories, and surviving files. These checks
do not establish live workspace discovery or agent invocation coverage.

`../test_skills_state.py` covers indexed attribution reconciliation, malformed directory containers and list
members, within-batch ownership changes, and orphan cleanup with persisted state. These are
component checks; live skill-download latency is unmeasured.

Claude answer delivery has offline transcript and subprocess coverage in
`../test_claude_answer_delivery.py`, including stdout preservation for text, JSON and
streaming JSON when UG redirects diagnostics to stderr, and the startup metrics handoff
at the Claude spawn. Ug's own delivery failures record `ug_cli_error` under the
`claude_answer_delivery` operation; Claude's own nonzero exits record none. Live model/gateway selection
and capability-hook activation are not covered here; interactive selection is unsupported.

`../test_code_plugin.py` covers the Code-scoped UG connector plugin with real
files and controlled native CLI boundaries: original registration names, Claude-only
filtering, Code-only discovery/authentication instructions, no duplicate MCP servers or
downloaded skills, no Cowork hooks or version metadata,
refresh after workspace changes and last-connector removal, scoped cleanup,
repeat cleanup, saved-root cleanup even after source deletion, config-root changes that
retain the old registration and saved root on installation failure, successful retry,
retained source after a failed removal, dry-run behavior, and
Code setup succeeding when Cowork setup fails. Native Desktop GUI discovery and
live connector calls remain unverified.
Generated-plugin component tests cover the packaged Code/Cowork Markdown templates;
Cowork's frozen prompt fixture protects discovery without startup sleeps and retry-later guidance.

`../test_cli.py` and `../test_desktop_configure_cli.py` cover MCP-only Claude eligibility
for Code guidance and Code refresh despite skill-download failures in single-agent and
managed configure. Failed MCP reconciliation preserves both plugins. Failed skill downloads
preserve the Cowork plugin while native Desktop connectors still sync after model setup.
Desktop lifecycle comparisons include connectors added through `ug mcp add`, retaining the
original model/authentication-field assertions across reconfigure.
Reconfigure regressions use real profile writers to check connector replacement/removal and
unchanged plugin files, with external setup/download boundaries controlled. These are
component checks, not native Desktop or live connector coverage.

CUJ6 compares parsed Claude user settings across repeated configure calls. Its
preservation check requires the exact UG Code plugin and marketplace entries
alongside every seeded user setting; unexpected additions or changes still fail.

`test_ug_configure_claude_desktop_custom_model` configures a custom model service whose ID
has no `claude-` marker, requires its numeric Desktop ID when discovery advertises aliases
(raw fallback otherwise) and full entity-name label in Desktop's profile,
and uses the generated credential helper and profile headers for ordinary and streamed
Messages inference. Request artifacts retain the actual payload, endpoint, header names,
and an allowlisted set of routing/protocol header values; credential values are omitted.
An empty stream fails with an explicit diagnostic. Initial setup selects Custom Model Location
through the real interactive picker. Reconfigure without a source flag must preserve the profile and complete another
Messages request. It also checks unrelated-profile preservation and revert.
Pass `--parent-schema` and `--claude-parent-model` for an existing service in an explicitly
selected workspace without a managed CodingAgentConfig. The test fails its prerequisite
check when a policy controls model sources; it never bypasses that policy. This checks
installed CLI behavior and live inference; no Desktop GUI is launched.

Long DNS-error classification and browser-login suppression have component coverage in
`../test_desktop_auth.py`, documented in the [main test guide](../README.md).
These cases simulate CLI diagnostics; they do not reproduce a live DNS outage or
Desktop's Windows process-start timeout.

Claude Desktop has installed-CLI lifecycle and subscription-relay coverage on Linux and
Windows. The lifecycle journey configures twice and reverts against an isolated native profile
path, preserves an unrelated profile and metadata, then runs the exact generated credential
helper and validates its token against the paginated live models API. It requires system.ai
Claude models without an MPS override and uses the profile's credentials and headers for a small
Messages request on `system.ai.claude-haiku-4-5`, requiring HTTP 200, a nonempty response model ID,
and nonempty assistant text without matching its wording. The service may return a provider model
ID rather than its alias; this does not pin or prove its backing model revision. The relay journey selects
the real subscription provider through configure and completes
Messages inference using the subscription token and separate Databricks header returned by its
helper. Non-relay MPS Desktop configuration is asserted in CUJ2's existing MPS configuration
journey and in the existing Anthropic, Bedrock, Foundry, and custom Foundry configure/TUI
journeys. Those journeys supply an isolated Desktop directory and explicit CLI profile,
then assert literal readable labels and unchanged routing IDs/provider headers in the
generated 3P profile. Databricks Hosted configure and the Desktop lifecycle journey also
assert `Claude Haiku 4.5`; CUJ2 requires that label for its dated Anthropic target, including
when discovery echoes the ID as its display name. Expected labels do not call the
application formatter. No extra configure or live task is added to these journeys.

Each of these two journeys supplies pre-existing Desktop account directories as inputs and
requires real Claude CLI installation of the Cowork plugin on both Linux and Windows.
Both platforms require the user marketplace source and registration,
one installed UG entry, and a matching cached version. It registers system.ai.web_search through
`ug mcp add --names system.ai.web_search`, then runs the command from the Desktop profile with the
MCP SDK. The check initializes the protocol, discovers web_search, and searches for Databricks'
official website. A successful result must contain a URL on databricks.com or www.databricks.com;
the response wording and search rankings are not asserted. No SQL compute is needed.
Both journeys verify reconfiguration preserves the profile/plugin and revert removes UG's entries
while retaining unrelated profiles and metadata. A separate local personal plugin is installed
through the real Claude CLI before configuration; its registry entry and installed manifest must
survive installation, reconfiguration, and revert unchanged. Revert also removes UG's marketplace
registration and generated user source. Root-file preservation is covered by component tests;
the integration journeys do not inspect OS-managed directories.
Desktop source placement, native-command simulation, root publication, CLI scope and
organization-plugin contents, per-user OAuth bindings, and machine-file removal have
[component coverage](../README.md). These checks use temporary destinations and simulate
external workspace, ownership, and Claude registration boundaries.
MDM recovery ledgers, cross-file restoration, interrupted/account-switch cleanup, and
deferred uninstall are outside this release. Their MDM-only component tests were removed
with that behavior; ordinary user-plugin and bundle recovery coverage is unchanged.
Standalone Desktop-only provisioning and its argument tests were removed in favor of
`configure --global`. Existing auth/MCP/tracing commands are unchanged; MDM-specific
saved-PAT coexistence tests were removed with that separate behavior change.
CLI-agent scope unit coverage isolates Desktop prerequisites; Desktop scope components
exercise macOS Desktop validation. Shared Claude PAT handling is tested against the global
Desktop OAuth branch. Command-local scope checks isolate machine prerequisites on macOS;
failure checks cover runtime prerequisites and publication, warning while CLI setup succeeds.
Global Claude/Codex auth-routing components cover external bearers, bearer commands, and
normal login. MDM delegates token retrieval to the existing helper; no live service-principal
authentication is exercised by these component checks.
These checks replace external authentication and do not exercise native macOS failures.
Other component regressions cover MCP-only requests bypassing Desktop provisioning,
intermediate runtime symlink trust, and Databricks/Claude CLI validation before MDM
authentication or publication. Desktop checks no longer block ordinary CLI setup. Omitted-agent selection and the
rejection of `--global --mcp` before Desktop publication also have component
coverage; these are not native macOS integration checks.

MDM component checks assert connectors/tool search in the managed plist and skills/hooks
in a required root organization plugin with matching version metadata. Provisioning and
updates leave user profiles and plugin registrations untouched. Plain `ug revert`
attempts both user and machine cleanup. Component checks cover sudo denial without
blocking user cleanup, retained state, retry, MDM-only installations, and no elevation
when nothing is installed. Foreign-policy preservation and binary-plist update/removal
also have component coverage. Root-start rejection tests were replaced with on-demand
elevation and caller-owned staging checks; actual sudo prompts still need native Mac validation.
The earlier LaunchAgent and per-user cache-sync behavior and its tests were removed; ordinary user-cache tests remain.
Native organization-plugin loading, restart-based updates, fresh-user timing, plist precedence,
and GUI skill/tool invocation remain unverified by these Linux/Windows journeys.
Follow the [MDM rollout checklist](../../docs/claude-desktop-mdm.md) before fleet rollout.

The existing Linux/Windows **Full journeys · Claude** jobs run both complete journeys against
the same workspace as their model calls. The workspace must expose system.ai.web_search and allow
the test identity to invoke it. No dedicated Desktop MCP test, separate fixture-workspace step,
or extra credentials are required.

These tests do not launch Desktop or establish GUI, skill execution, browser consent,
token renewal, or injected authentication-failure/reconnect recovery. CI supplies the supported
bearer override. See the [native testing plan](../../docs/claude-desktop-integration-testing.md)
for those remaining checks. The standalone test runtime pins the MCP SDK used for protocol calls;
it stays separate from the installed UG runtime and its dependencies.

Codex desktop has managed-fixture coverage in `test_ug_configure_codex_desktop.py`. It
configures twice beside user-owned `~/.codex/config.toml` settings and checks the stable catalog
pointer and an unchanged repeat configure with no restart notice; a second case keeps a user-owned
catalog pointer through configure and revert. Revert of ug's pointer is covered by
`test_ug_codex_managed_model_discovery.py`. It does not cover desktop tracing (its systemd/launchd
service needs a user session), the GUI, or inference.
`test_ug_codex_desktop_macos.py` covers the GUI and inference on macOS only: after the same managed
configure it opens the pinned ChatGPT desktop app, answers onboarding and sends a prompt through
Accessibility clicks and real keystrokes, and requires the exact answer on screen and in the
app's rollout, with `system.ai.gpt-5-6-sol` as the completed turn's model. The harness launches
the app with its Sparkle updater off through the app's own `CODEX_SPARKLE_ENABLED` gate, so it
cannot replace the SHA-pinned build mid-job, and every launch asserts the installed version is
the job's pin. Each click is one native command that activates the app, waits for the element
and clicks it — one mouse click posted once the element's frame has stopped moving, read after
activation from the same traversal that found the element (the app's web controls accept AXPress
without acting on it, and a dialog still animating in reports a moving frame);
traversal failures surface as `AX error:` lines instead of an empty tree, and
a dismissal wait treats a traversal that failed partway as not settled, so a busy app can no
longer look like a left dialog. Onboarding dismissals wait for the dialog to leave, clicking
its button again every 10 seconds while it stays (the app can drop a reported click) and
recording the stuck tree on failure at 120 seconds. It
then clicks an absent label in the same app and requires a nonzero helper exit with the native
four-column accessibility tree captured before the fatal error in command evidence.
The shared macOS harness also saves `chatgpt-lifecycle.json` beside each test's command
artifacts (in `harness-latest-desktop` or `integration-codex-desktop-macos`). Its last 128
launch/tree/exit observations include timestamps, read durations, pre-cleanup process status,
AX trust/errors/window counts, and normal-layer WindowServer counts, including offscreen windows.
The first observed AX/WindowServer window times survive history truncation. CI run/attempt URL,
head SHA, test, PID and runtime versions correlate the evidence; unavailable metadata is null.
No new window titles, UI text, prompts or credentials are retained. Component checks in
`../test_macos_ax_harness.py` exercise a controlled missing-control failure, privacy/bounds and
collection-error isolation; native macOS metadata collection still needs CI validation.
These diagnostics do not change assertions, retries or timeout values, and do not establish
Apple Events permission state or the recipient of the app's `AESendMessage -1712` errors.
`test_ug_codex_desktop_windows.py` is the same journey on Windows, driven through Windows UI
Automation: each screen gets 60 seconds and the answer four minutes, and the only retry is one
visible Try again per sandbox-readiness error screen, within that screen's deadline. Setup
already saved as elevated is accepted without its banner. It saves
a screenshot of the app window as evidence. It also requires the app's model picker to list only
the managed model, under its readable name (`5.6 Sol`) rather than the raw id.
The picker's Enter is sent only once the picker holds keyboard focus; the helper focuses it
again, within 45 seconds, if the app took focus back while reloading models, and fails before the
60-second response timeout so its own error and focus metrics are reported.
Composer reacquisition preserves the original click's name predicate after editor
replacement. An omitted name requires one enabled, on-screen editor within the
same owned GUI process; explicit names remain exact under the initial click's
normalization. Multiple or nonmatching candidates refuse typing. Real WPF
component cases in `../test_windows_uia.py` cover renamed unnamed editors and
named/ambiguous refusals. Windows run 52853083645 at `6f58519f` passed all five
native typing cases and completed the second-chat and Back/Forward status receipts.
The final settings assertion was reached and failed; routing and the first settings
check also failed. This is verified UI recovery, not full native acceptance. The existing
45-second focus deadline, process/focus checks and native completion, control and
settings assertions are unchanged.
The Windows inference-only journey explicitly completes sandbox setup and the same
post-restart readiness check as the skill journey before sending its first prompt.
Both modules also run `test_ug_codex_desktop_*_routes_a_completed_subagent` with a routing-enabled
fixture in separate smart-model jobs after the CLI smart-routing shards finish. They require a correlated router decision, a completed native child on that selected
model, and a completed parent turn on its configured model.
Both inference cases wait for the rendered draft, click Send, and require the user prompt in
the native rollout before the answer wait. Failed answer waits also retain rollout evidence.
Each module also runs `test_ug_codex_desktop_*_skill_calls_mcp`. It reuses the same
CI OAuth bearer as the inference cases, saving it in an isolated CLI token profile through
`databricks configure --host <workspace> --profile codex-desktop-ci` with redacted stdin.
`databricks current-user me` verifies that profile before configure/add. The test removes
bearer and bearer-command overrides and uses the default CLI config location. UG selects
`--profile codex-desktop-ci --use-pat`, its existing saved-token mode also used by the Cowork
connector tests, so the MCP proxy reads the credential from disk without forwarded auth
environment variables. No new PAT is minted; the credential remains the runner's short-lived
OAuth token. The profile is removed with the disposable home and is never uploaded.
Browser sign-in, OAuth-cache lookup and token refresh are not covered. The token must remain
valid for the journey; expiry fails the test. The inference-only cases keep their existing
bearer setup.
After managed configure,
`ug mcp add --agents codex --names system.ai.web_search` registers the real search service.
A user-authored skill in the session's `$CODEX_HOME/skills` points to a reference file containing a fresh query
and completion token. Windows completes sandbox setup through the visible Continue button.
It waits through a missing or partially written config within the same setup deadline, then
reads the elevated mode saved by the app after success, without writing native settings or
depending on the transient success banner, and retains early MCP/setup diagnostics in evidence.
The wait for setup's app-server restart counts the app's events from launch, because the app
can start setup itself before the first onboarding click.
The Windows app runs in a job object, so teardown ends every process it started, including
ones whose parent already exited, before requiring the app's log capture to finish.
After setup's app-server restart, a visible readiness error gets one Try again recheck before
Send. A persistent error fails; this does not resubmit a task or change sandbox permissions.
Before sending its prompt, the Windows skill journey waits up to 120 seconds for the app's
first-launch runtime install to report `installed`, because the app restarts MCP servers when
the install finishes.
Both platforms wait for the typed draft, click Send, and require the user prompt in the native
rollout before the answer wait. The GUI prompt names only the skill. Success requires the token on screen,
a completed Codex Desktop/Databricks turn on the managed model, and native `McpToolCall`
receipts in that same turn with the reference query, successful status and nonempty MCP content.
The on-screen token counts only inside the app's Conversation area, because the app can title
the chat with the token before the answer exists.
The skill/MCP check selects the single root rollout while retaining child rollouts as evidence.
Missing or ambiguous roots fail; a child's successful call or answer cannot satisfy the root's checks.
Every matching call is checked; additional successful calls are allowed, including calls made
through code mode. Native approval dialogs must name web_search on the expected server and show
the hidden query before the test clicks Allow once; unexpected or ambiguous approvals fail.
These journeys use the same pinned apps and managed workspace as inference;
the workspace identity must have access to `system.ai.web_search`. They cover local skill
execution and MCP invocation, not UC skill downloads, connector browser sign-in or search ranking.
`../test_codex_desktop_evidence.py` checks hidden reference inputs and rejects missing/failed
receipts, unrelated servers/queries/turns, wrong origins/models and incomplete answers offline.
It also rejects false submission evidence and checks profile setup failure propagation
and removal of inherited credentials. `../test_cuj_session.py` covers shared token redaction
from stdin/stdout/stderr, including stripped whitespace-padded tokens after removal from the
session environment. Blank credentials do not alter ordinary output whitespace.
These component checks do not establish live authentication or MCP execution.
`scripts/run_integration.py` ignores both modules unless `--desktop-app` is passed, which only the
desktop CI jobs do, so a local run never drives a developer's installed app.

The separate [dedicated-workspace CUJ](../e2e_cuj/AGENTS.md) lives in `tests/e2e_cuj/`
and runs directly with pytest. It does not use this suite's runner or config fixtures.
It reuses the session, terminal, file-task, and transcript helpers in `utils/`.
Its Claude/Codex evidence helpers keep scenario-specific assertions separate from shared mechanics.
Workspace config/catalog reads use its base class's Databricks SDK client. Configuration
is read-only and checked for changes at teardown; concurrent readers need no reservation.
CUJ2 has four separately collected cases for exact published MPS/MCP configuration, Codex
inference, Claude inference, and Claude smart routing with an MPS. Its catalog checks require the fixture's exact native APIs,
model, provider type and target restrictions. Offline checks accept Responses alongside Chat
Completions in either order and reject missing or additional APIs. CUJ2 expects only
`gpt-6-luna` in its OpenAI MPS and as its Codex default. CUJ1 and CUJ6's Codex Luna
selection is `system.ai.gpt-6-luna`; their published model lists and CUJ6 phase C default
must be provisioned accordingly outside the tests. Both CUJ2 inference cases ask
for a short greeting and require a
completed parent turn matching the submitted prompt with a nonempty answer, plus the expected
provider/model and paired HTTP 200. Random IDs correlate requests; answers need not repeat them.
The smart-routing case checks that Claude's default Model Provider Service support carries the
managed MPS header on both first-prompt and subagent route selections, which return HTTP 200.
File, skill, MCP and subagent tasks retain their expected-value checks.
The config equality also accounts for the workspace's fixture
skill name as data; skill download and invocation are not covered.

The dedicated smart-routing CUJ in `../e2e_cuj/test_cuj4_smart_routing.py` runs the original
managed-default and explicit-model cases, with explicit-model bypass assertions enabled for
both Claude and Codex. Two parameterized tests run all six
`SMART_ROUTER_CONFIG_VERSION` values: one per agent checking first-prompt routing, orchestrator
context in inference input, and a completed explicitly requested native subagent, and a
Claude-only one checking the status band and hint row at launch and across off/on toggles.
This is not automatic orchestrator-delegation coverage. No workspace configuration is modified.
The named-model bypass case requests Claude's native `sonnet` alias and Codex's offered
`system.ai.gpt-6-luna` ID: Codex does not accept the family shorthand `luna` on `spawn_agent`.
Both still require completed child and parent turns, served inference on the named model, and
no route-selection request. Offline completion checks cover the full Codex ID, missing or
wrong-model children, and incomplete parent turns; they do not prove live spawning.
The `subagent_orch_v2` selector is covered offline only as an alias of the V1 flag set; it has
no live run in this CUJ.
CUJ4 matches both Codex 0.154.0's top-level tools and 0.162.1's Responses Lite
`additional_tools` input items. Encrypted child messages match the routed task name
to the recipient. Codex 0.165.0 plaintext child messages match the exact `NEW_TASK`
envelope, including sender, recipient, and routed prompt. Both child formats require
tools and follow the routing checkpoint. User prompts still match exactly.
The shared preset CUJ runs both agents for every version and derives routing and
orchestration assertions from each agent's resolved flags. Both must complete a native
child task. `subagent_orch_v0_claude_only` routes Claude's child; Codex uses the managed
default without routing requests, new router decisions, recipe headers, or orchestrator context.
Enabled Codex presets check `x-codex-turn-metadata` on successful parent and child
inference: the recipe matches the router selector, `/root` has state `on`, and the
child's `agent_name` ends in `__sr_on`. Both retain the matching legacy recipe
header and omit the payload field; disabled Codex presets omit routing metadata fields.

Agent-specific smart-routing preset component checks cover shared base presets, explicit agent mappings,
complete per-agent validation, session precedence, and preserving the preset selector
until managed-default agent selection. They also cover the runtime opt-in's Codex-only value.
These checks do not establish live agent coverage. The compact-root revision also has a
native Claude Messages/real-hook component test with controlled model and router responses;
it requires a routed child and decision row, not live inference.

The shared request recorder and native compatibility-retry checks live in
`utils/request_recorder.py`. The CUJ adapter keeps its existing
configuration glue and imports those helpers; request forwarding, header
redaction, and paired response assertions retain their behavior.

CUJ3 and CUJ4 require a non-empty HTTP 200 for inference. Claude 2.1.290's known
thinking-display 400 is accepted only when the next inference request with the same system
context and session metadata removes `display`,
preserves every other payload field, and succeeds; adaptive and enabled thinking are covered.
The native retry may also encounter `safeguards: Extra inputs are not permitted`; that
requires the next recorded attempt to remove only `safeguards` and reach a non-empty 200.
Offline regressions check both CUJs and reject changes to the model, prompt, budget, or effort.
Each preset cleans up interactive OS-managed settings with public `ug revert`, even on failure.
Delegated CUJ tasks wait for the native child's hidden file value, independently of the parent's
final turn. Offline checks reject parent-only answers. First-prompt tasks retain parent-turn evidence.
The CUJ terminal waits for stable billing-notice rendering before Enter and observes dismissal;
an offline PTY regression also exercises a later notice during child work.
Claude child HTTP prompts may carry one appended newline after the route-selection checkpoint;
offline cases reject any other prompt changes and retain exact Codex matching.
Offline CUJ cases also cover Codex delegated-turn completion and task-request matching;
see `../e2e_cuj/README.md` for the evidence requirements.

The [catalog discovery journey](../e2e_cuj/README.md) uses the CUJ3 workspace to check
agent-compatible pickers (including GPT Luna for both agents), schema exclusions, configured
defaults, and real inference, including an explicit Claude headless task on GPT Luna.
Claude's decoy catalog includes both decoys while the scoped picker excludes both.
CI collects it through the shared `dedicated-cuj` job. Its request checks accept the known
Claude thinking-display 400 only with a successful, otherwise identical native retry.

The Claude Bedrock journeys use Unity Catalog service-credential auth
(`eng-ml-inference-bedrock-inference`) and frontier models. The configure journey selects
`us.anthropic.claude-sonnet-5-5` from the restricted
`main.ucode.ci_bedrock_runtime_svc_cred_filtered_models` service (Sonnet 5.5 + Opus 5.5, us-west-2).
The headless journeys pin Sonnet 5.5 through the allow-all
`main.ucode.ci_bedrock_runtime_svc_cred_all_models`, and Opus 5.5 through the filtered service.
`test_ug_configure_claude_bedrock_mantle_mps` selects
`main.ucode.ci_bedrock_mantle_svc_cred_claude` through the real configure picker, verifies the
saved provider and Claude provider header, then launches the real TUI without a provider override
on `anthropic.claude-opus-5-5`. It requires a completed file-reading task, the selected response
model, normal exit, and disabled smart routing. This replaces the Mantle headless journey and
runs in the full Claude lanes on Linux and Windows. The Mantle service uses us-east-1.
Override its inputs with `--claude-bedrock-mantle-provider` and `--claude-bedrock-mantle-model`.
Codex has both headless and interactive journeys for Bedrock Runtime and Mantle.
`test_ug_configure_codex_bedrock_runtime_mps` and
`test_ug_configure_codex_bedrock_mantle_mps` each select their provider through the real
configure picker, verify the saved provider, and launch the real Codex TUI without a
provider override. Each requires a completed file-reading task, the selected model,
normal exit, and disabled smart routing. Both run in the full Codex lanes on Linux and Windows.
The Runtime journeys pin `us.openai.gpt-5.6-terra` through
`main.ucode.ci_bedrock_runtime_svc_cred_all_models`; the Mantle journeys pin
`openai.gpt-5.6-terra` through `main.ucode.ci_bedrock_mantle_svc_cred_gpt` (us-west-2).
Override these inputs with `--codex-bedrock-runtime-provider` / `--codex-bedrock-runtime-model`
and `--codex-bedrock-mantle-provider` / `--codex-bedrock-mantle-model`.

This suite runs the **installed product** through subprocesses, against the same
`UCODE_TEST_WORKSPACE` used by the existing e2e tests. It does not import `ucode`,
patch application functions, substitute agent executables, run a fake gateway,
or construct ug state files. The normal test suite checks these boundaries.

The Claude mod entry point has separate native component checks in
`../native_claude/test_mod.py`. Claude 2.1.323 validates the module and runs its
TypeScript event-forwarding and launch-option tests in a dedicated CI job. Component tests cover unreadable per-session controls and missing-file fallback on both mod paths. The
existing Claude skill-toggle journeys check the live recipe payload field (launch recipe at launch and after off/on, DISABLED after off).
See the [routing-off feedback coverage](../README.md#routing-off-feedback-coverage) for native
component checks, including capture setup diagnostics, rejected control processes and
invalid control replies, and their limits.
Collection controls and exemptions
are defined in the [routing-off feedback rules](../../README.md#routing-off-feedback).
The Auto form component scenario installs the bundled Smart Router skill and checks that
an off command leaves routing enabled and the form open before completing manual selection;
command errors fail with their saved diagnostic. It uses fixture Messages responses, not live inference.
Failed routing writes during Auto-form submission are covered by the event-component
suite in the linked coverage; those checks do not establish live delivery.

Live acceptance requires an approved session running the matching UG and Isaac
changes. Trigger off, open its feedback ID on the receiving side, and verify the
native trace, surrounding context, empty manual text and analysis eligibility.
In Omnigent, verify that its already-collected marker prevents an additional report.
Component tests and synthetic signed-upload fixtures do not establish this result.

The live skill-toggle and metadata journeys require completed native results,
actual controls, and completed root answers; shell approval dialogs fail the journey.
Manual model-picker validation should submit an authorized reason, verify original-task and routing
context, confirm the delivery result, and retry the saved report after a delivery
failure. Live manual-picker submission and native off's Omnigent deduplication
remain coverage gaps. Existing threads created without the native tool still need
an updated launch/new thread, with no shell fallback or automatic conversation restart.

The Isaac feedback form and background delivery notifications need a separate
manual check with the released Isaac skill and existing capture/retry CLI:

1. Select each feedback category and submit. Check immediate form dismissal
   without a model request, completion during another task, local previews,
   text-only Other reports and upload permission failures.
2. Open a report for task A, then start task B. Check that submission and an empty
   retry after failed placement still report A. New feedback text must select B,
   both with an explicit category and through the category picker. Keep the form
   open, narrow the terminal, and edit long feedback; the earlier-task notice,
   preview, input and Cancel button must stay visible. Verify the received text.
3. Use Cancel and physical Escape, then start a new report; it must select the
   latest task. Cancelling a manual report during preparation must prevent upload.
   Start direct-text feedback while its form is open, cancel during preparation,
   then start a manual or Auto report. The older command must stay silent and the
   successor must submit its own task; without a successor, retry guidance remains.
   Clear with a form open and check that the old pane closes. Resume
   another session and check its own history. An empty-session retry must retain
   its empty target after a later task.
4. Leave Auto after failed manual feedback; the report must select the current
   task. Retry a failed Auto form with the same `/model` choice or empty
   `/isaac-feedback`; both must retain the target, and manual feedback must leave
   routing enabled. Repeat after an intervening failed empty feedback retry.
   Replace a placed Auto report with empty manual feedback after a later task;
   the Auto pane must close and the manual report must retain the earlier task.
   New text must select the task current when the command starts, even if another
   task arrives while the previous pane is closing.
   A different manual-model choice must select the latest task and that model.
5. Reselect Auto while a turn-off or unplaced report is pending, then open and
   submit new feedback. The abandoned report must not block it or leave a late
   pane. After replacement submission, select Auto again before the old form finishes;
   it must stay silent. A manual form cancelled before opening without a replacement
   must show retry guidance.
   A placed manual report, including one reusing a failed Auto target, must
   keep its original task through `/auto`, `/model auto` and native Auto reselection
   after later work. Submitting it must leave routing enabled.
6. Refuse a form in an empty session, reselect Auto, start task A and refuse its
   manual-model report. Start B and retry the same model; the report must still
   refer to A.
7. Verify frozen routing settings across later toggles, immutable saved evidence,
   the delivery result and retry of a saved report after delivery failure. In a
   session launched with routing, feedback must remain asynchronous after routing
   is turned off. A session launched without routing uses the existing feedback
   skill without loading the router plugin.

See the [component coverage](../README.md#routing-off-feedback) for
controlled feedback lifecycle, malformed-block forwarding and race checks. Those
checks and the gateway toggle journey do not establish native form behavior or
receiving-side task attribution.

The existing unit tests keep their fixtures. Integration has an independent
pytest configuration and uses `--confcutdir` so those fixtures cannot leak in.
It is not collected by the default `uv run pytest` command.
The Claude subagent skill-toggle journeys open `/tasks` after the final calculation
and wait up to 180 seconds for "No tasks currently running", a native menu containing only
completed task rows, or a completed task detail panel before submitting `/exit`.
Detail panels accept native and routed agent-type titles, with the completed status and
native footer still required. Claude 2.1.290 retains finished children in a
`Completed (N)` list, so the empty-state message is not required when the list has exactly N
checkmarked `done` rows and no running or scheduled section. Claude 2.1.327 omits that count
and changes the footer to "↑/↓ to navigate"; every visible task must still be checkmarked
`done`, and an empty Completed section is not completion evidence. The helper observes menu dismissal
after Escape before typing `/exit`. Offline PTY checks reject active/scheduled tasks, partial
lists, running detail panels, and completed-task text outside the native task view.
It neither stops tasks nor confirms an exit dialog. Process exit retains its 30-second
timeout. Offline PTY checks cover this ordering.
The shared wait also runs before CUJ4's Claude delegation sessions exit, after delegated-task
evidence is checked, because Claude can resume a child after its first completed answer.

`../test_startup_imports.py` covers the bare version fast path, deferred imports,
metadata fallback, and other-argument dispatch as component checks. Installation
checks exercise both `ug` and `ucode` help and version output with freshly resolved
dependencies, including Typer's type-display API. `../test_cli.py::TestHelp` protects
the help layout across supported Typer versions. Neither suite asserts end-to-end
agent startup latency. The component suite also checks that
version output alone cannot establish CLI health when startup dependencies are
absent; use `--help` for the startup-import probe.

`TestSpinner` in `../test_ui.py` covers waking a waiting animation thread on
normal and exceptional exit, terminal-line cleanup, and no animation for redirected
output. These synchronized component checks do
not measure live agent startup or gateway latency.

`TestEnsureDatabricksCliVersion` in `../test_databricks.py`
checks that repeated launch preflights reuse a successful CLI version probe, higher
minimums recheck insufficient cached versions, and an installer invalidates discovery.
The installer result is checked before another version gate can refresh it, and the
unparseable-version case preserves the cold-failure probe count.
These component checks do not establish end-to-end launch latency.

Agent-specific bundled instruction selection and prompt/compaction hook content
are covered in `../test_skills.py`; those component checks do not run live agents.

Custom OAuth startup with an expired ordinary profile has no automated integration
coverage. Validate Claude's default, model-location, and provider catalogs in Isaac
with the custom OAuth profile.

`TestChildStdoutLaunch` in `../test_cli.py` covers clean Claude print-mode and
Codex exec/app-server stdout, early launch errors, and forwarding through ug's `--`.
Token membership before the agent's `--` intentionally also matches option values and prompt
tokens; component tests verify this only moves UG diagnostics, preserving agent arguments/stdout.
`TestBootstrapStdout` in `../test_agents_init.py` exercises real subprocess streams
with substituted installer/upgrader commands, including failures and native handoff.
These component checks do not establish live installer, Isaac, or inference coverage.
`TestInstallDatabricksCli` in `../test_databricks.py` checks that Windows PATH refresh
discards a cached missing CLI and reuses an existing WinGet alias or persisted user PATH
entry across repeated bootstrap. It does not establish a live Windows launch.
The live Claude/Codex headless prompt-argument and stdin journeys require raw stdout to parse
as JSON/JSONL, without discarding non-JSON lines before checking the completed file task.

The Claude explicit-model journey covers both `--model VALUE` and `--model=VALUE`
before and after ug's separator, with no workspace policy. It requires a completed
file task, the requested model with output tokens in JSON `modelUsage`, and no routing
wrapper. Use the runner's `--claude-model` option to reproduce a specific model.

Codex covers `--model VALUE`, `--model=VALUE`, and `-m VALUE` before ug's separator
and within native `exec`, asserting the completed turn's selected model. Codex has
no UG-owned `--model` option: all three spellings are forwarded to Codex in either position.

The `smart_defaults` wire schema, legacy `spend_tiers` cache reads, and recommendation
request gating are covered by unit/component tests listed in `../README.md`. This suite
does not yet assert live `recommendModel` request counts for configs with and without tiers.

## Dedicated-workspace CUJ5

[`../e2e_cuj/test_cuj5_budget_defaults.py`](../e2e_cuj/test_cuj5_budget_defaults.py) runs
four budget cases in the shared `E2E CUJs` job against the fixed 1% tier. The above-tier
cases use `UG_CUJ_SP_CLIENT_ID` / `UG_CUJ_SP_CLIENT_SECRET`; the below-tier case uses
`UG_BUDGET_CUJ_SP_CLIENT_ID` / `UG_BUDGET_CUJ_SP_CLIENT_SECRET`.

### If the above-tier CUJ5 cases fail

- **Symptom:** the three above-tier cases fail on `recommended_agent == CODING_AGENT_CODEX` with
  `current_spend: '0'` and `recommended_agent: 'CODING_AGENT_CLAUDE_CODE'`, usually on the 1st–2nd
  of a month. The below-tier case still passes.
- **Cause:** budgets reset monthly. These cases need `UG_CUJ_SP_CLIENT_ID`'s monthly spend at or
  above the tier on budget `25c4ce5c-fcd6-4d00-8266-69030cc1a236` in
  `https://dbc-497adeef-62c0.cloud.databricks.com`, and nothing else spends as that principal there.
  The daily [`cuj5-spend-seed`](../../.github/workflows/cuj5-spend-seed.yml) workflow restores it.
- **Fix:** run `gh workflow run cuj5-spend-seed.yml --repo databricks/unity-gateway`, wait until
  `recommendModel` returns Codex/Luna (usually within minutes), then re-run CUJ 5. Don't change the assertions or
  treat it as a code regression.
- If `current_spend` is at or above the tier and the backend still recommends Claude, it is a real
  backend or recommendation regression: investigate it normally.

Run from a clean POSIX runner with both credential pairs set:

```bash
UG_CUJ_SP_CLIENT_ID=... UG_CUJ_SP_CLIENT_SECRET=... \
UG_BUDGET_CUJ_SP_CLIENT_ID=... UG_BUDGET_CUJ_SP_CLIENT_SECRET=... \
uv run --with pexpect==4.9.0 --with pyte==0.8.2 \
  pytest --confcutdir=tests/e2e_cuj tests/e2e_cuj -v
```

All four cases submit no inference tasks. The above-tier bare-launch case checks
`ug usage --all` against live budget figures, the Luna recommendation, and Codex
startup; it does not assert that Codex applies Luna. The below-tier case verifies
Claude/Sonnet selection and checks the spend percentage when the backend supplies
budget figures.

The explicit `ug claude` case verifies that startup displays the backend's Codex/Luna
recommendation while its generated `ANTHROPIC_MODEL` setting and native header select
Sonnet, then exits. It does not verify Claude's inference model.

The explicit `ug claude --model <Sonnet id>` case runs `ug configure` in a terminal, so it writes the
OS-managed file through the runner's passwordless sudo. It checks that the launch still displays the
Codex/Luna recommendation and that Claude's native header selects Sonnet. It also requires
`~/.claude/ucode-settings.json` and `/etc/claude-code/managed-settings.json` to stay
byte-identical to what `ug configure` wrote, with Sonnet as `ANTHROPIC_MODEL`. A following plain
`ug claude` must start on Sonnet without rewriting either file. The workspace publishes Sonnet as
its only Claude model, so the explicit model equals the admin default: this proves an explicit
`--model` writes no file, not that it switches models. That switch is covered by CUJ 1, without a
budget. A Claude budget pick that differs from the admin default, alone or with smart routing,
has unit coverage in `../test_agent_claude.py` and `../test_cli.py` only: no CUJ workspace
publishes such a tier. This case also covers startup only, not inference.
All four cases leave workspace and budget configuration unchanged.

`../test_usage.py`, `../test_budget.py`, and `../test_cli.py` cover top-five selection
by usage percentage, `--all` without an opt-in, short IDs on every entry,
resource-name ID extraction, unavailable usage, and errors.
CUJ5 compares a known personal limit's displayed spend, threshold, and percentage
with live values before and after `ug usage --all`.

Dashboard-link component coverage in `../test_usage.py`, `../test_databricks.py`, and
`../test_workspace_selection.py` checks the authenticated dashboard GET, workspace selector
headers, the optional footer after limits or empty/unavailable-budget messages, literal
URL rendering, and omission for absent URLs or failed lookups. One representative
failure reason covers the optional lookup; existing budget tests cover `--all` separately.
An explicit missing-URL case checks that no footer or extra blank line is printed.
Presentation checks use a real Rich Console at 40 columns with explicit modern-terminal,
legacy-Windows, and redirected modes. Modern terminals emit the hyperlink target; legacy
Windows output keeps the full styled URL without OSC 8 links. Checks also cover the bold
label and link indicator, trailing blank line, URL color, and intact long URLs. These
checks do not establish native Windows console behavior or live dashboard navigation.

Shared subprocess command resolution is covered by `../test_subprocess_cross_os.py` and
enforced by Ruff. These component checks do not establish native Windows coverage
for every agent; the Windows journeys below validate their explicitly selected paths.

Shared UTF-8 text defaults, decoding-error handling, explicit overrides, and unchanged
binary output are covered in `../test_subprocess_cross_os.py`. Consumer regressions in
`../test_databricks.py` and `../test_codex_catalog.py` force a cp1252 default at the
subprocess dependency. These are component checks, not a separate live integration journey.

The provider component checks in `../test_claude_search_provider.py` verify that
copied marked helpers remain available in user aliases, project config, and strict
caller config. Only the verified launch override suppresses its catalog; these
local JSON-RPC checks make no model request and are not native integration coverage.
The same component suite checks ownership retention across an empty search-model
catalog and subsequent external handoff or standalone refresh. That recovery path
does not yet have a live integration journey.

Fresh Claude-only and provider-mode search discovery and registration are covered by component
tests in `../test_claude_search_discovery.py`, including legacy catalog fallback,
a UG-owned saved search model refreshed on full discovery, and no available GPT model.
`../test_cli.py` checks provider mode
replaces saved legacy search names with UC model-service IDs and preserves agent models,
including fallback when UC discovery is empty or unavailable. Live search remains
outside this integration suite. The component discovery matrix covers preferring UC GPT-6 Luna,
then UC GPT-5 Mini, then the discovered default in standard and provider-mode setup. Legacy
catalogs retain their existing default, with one case per setup path. `../test_agent_claude.py`
keeps explicit overrides ahead of that order and checks invalid saved model entries are skipped.

CLI token memoization and capability-gated `--no-browser` re-auth are covered by
component tests in `../test_databricks.py` and `../test_mcp_web_search.py`, including
wall/monotonic expiry across suspend or clock rollback, forced refresh, concurrent
fetches, login invalidation, confirmed credential-error caching, and transient-failure
recovery. Connection-login component tests also check invalidation on every login
attempt and fresh tokens on async proxy retries. This suite
does not assert live token-fetch counts, stale-profile recovery, or launch-time
savings; credential/profile routing is unchanged.

Overlapping the model-service listing with the gateway probe, and the cached gateway
verification that lets warm launches skip that probe, are covered only by component tests
in `../test_cli.py`. Loopback HTTP checks cover skip-discovery web-search overlap, ordinary
discovery with process-cache reuse, and no listing for a skip-discovery Codex-only launch.
Claude launch component checks also cover a cold server-side-search launch with managed defaults
that probes without listing, followed by a warm launch that reuses saved verification after
process caches are cleared. Relayed launch checks retain the search-model lookup and assert the
selected model is saved to state. Model-services requests use loopback HTTP; configuration and
launch are faked at the CLI boundary. `../test_cli.py::TestExternalCodexConfigCatalog` checks
late managed-policy fallback, hidden-only catalog rejection with empty and stale saved model lists,
and catalog source preservation using loopback model-list HTTP; agent handoff is captured rather
than starting native Codex. Fallback after process restart is not exercised. Unchanged native-deny
selection has component coverage in
`../test_agent_claude.py::TestServerSideWebSearchOptIn`, including user/managed and project denies
for normal and routed launches; this does not establish live policy behavior.
Controlled failure checks cover abandoning the listing after a failed probe and propagating
listing exceptions without saving state. The `skip_preflight` checks remain separate. This
suite does not assert live request overlap, probe/listing timing, cached verification, or
launch-time savings.

`test_ug_configure_scope.py` runs, for Claude and Codex separately (Linux/macOS only), plain
`ug configure`, `--user`, `UG_SKIP_OS_SETTINGS=1`, and `--global` over a user-owned
`~/.claude/settings.json` or `~/.codex/config.toml`. It checks which of the per-user ug file
(`~/.claude/ucode-settings.json`, `~/.codex/ucode.config.toml`) and the OS-managed file exist, that
both point at the workspace, that the user-owned file is unchanged (plain configure keeps the user's
keys), and the saved `config_scope`. A headless launch must then answer through the gateway without
changing the OS-managed file. `--global` refuses an installation in a home folder, so that case runs
a second, shared installation of the version under test in `/opt`: the runner's Python is copied
there and the runner's frozen package set (`installed.txt`) is installed from the same index, as
`scripts/mdm` does. Its managed auth helper must point at that installation. The suite uses the
runner's passwordless sudo and does not count password prompts.

The sudo-session regression checks live in `../test_managed_files.py` and `../test_cli.py`.
They cover shared-worker invocation counts, shutdown/cancellation, and temporary-file failure
handling without sudo.
This integration suite does not yet assert password-prompt counts with sudo credential caching
disabled; that requires a disposable workstation/VM with an explicit sudo policy.

Caller permission-deny preservation is covered by `TestBuildClaudeArgv` in
`../test_agent_claude.py`, including direct, relayed, and routing configuration output.
Native parent/child enforcement and the distinction between technical search exclusion
and a semantic search deny are not yet covered by this integration suite.

`TestEnsureHooksModulesGate` in `../test_agent_claude.py` uses real local locks to cover
already-enabled launch gates without lock acquisition and updates that re-read after
another writer changes the file. It also covers stale flags, dry-run, invalid/unreadable
files, and concurrent MCP updates. The controlled benchmark in
`scripts/benchmark_claude_hooks_gate.py` isolates lock contention; neither it nor these
component tests establishes live Claude startup latency or production p90 improvement.

OpenCode `--model` / `-m` selection is covered by unit/component tests in
`test_cli.py` and `test_agent_opencode.py`: the shared CLI passes raw model values,
and the OpenCode launcher validates and converts them before starting the native
process. The CLI still requires an available default model before launch, even
when an explicit model is supplied. The live OpenCode journeys are the two headless
cases in `test_ug_opencode_headless.py`: the default-model prompt case and
`test_ug_opencode_headless_gpt_model`, which passes `--model` with a GPT model from the
configured `openai` bucket and records the gateway's Responses traffic. `-m` and the other
providers' explicit models have no live journey. OpenCode and Kilo provider journey via TUI:
not covered. Kilo has no live journey; its coverage is the shared component tests.

Copilot CLI has two live headless journeys in `test_ug_copilot_headless.py`, one per
wire API (Anthropic Messages for Claude, Responses for GPT). Both go through the
session's loopback proxy and check that no file under the session home holds the
Databricks credential. `test_ug_copilot_lifecycle.py` signs in through
`DATABRICKS_BEARER_COMMAND` (`utils/pat_bearer.py` mints 15-minute PATs) and has the agent
revoke them mid-task: once to require a refresh, once with sign-out to require the
sign-in-expired message. It also covers configure/revert, including upgrading from ug v0.2.0, which saved the bearer. Refresh near natural expiry is
covered by the hermetic proxy tests in `tests/test_gateway_proxy_integration.py`.
`test_ug_copilot_models.py` covers the per-session model registry: one setup runs a
Claude task on a model older than its family's newest (only the full catalog registers it)
and then a GPT task chosen with Copilot's `databricks-responses/<model>` form, another setup runs a
GLM, a Kimi and a DeepSeek task on `databricks-completions`, another runs a Grok, a Qwen and an
Amazon Ergo task (offered because of their listing) and refuses `gpt-oss`, an unknown model fails before Copilot
starts,
and the TUI switches from Claude to GPT with `/model` mid-session. Model evidence comes
from Copilot's own `~/.copilot/session-state/*/events.jsonl` (`utils/agents/copilot.py`).
`test_ug_copilot_model_location.py` launches Copilot from fresh state with `--model-location` on the
model-discovery schema and completes a file task on its Claude-compatible model service.
`test_ug_copilot_providers.py` runs Copilot through the MPS fixtures below: a file task on the
Anthropic service's model, on the OpenAI, Azure OpenAI and Microsoft Foundry services' `gpt-6-luna`, and
on a named model of the Bedrock allow-all service; launching on the relayed service fails before Copilot starts.
`test_ug_copilot_mcp.py` adds `system.ai.web_search` with `ug mcp add --agents copilot` over a
developer's own disabled server, checks Copilot's `copilot mcp list --json` and `ug mcp list`, runs
a headless task whose tool call Copilot's session events record as successful, and reverts.

Antigravity CLI has seven live headless journeys in `test_ug_antigravity_headless.py` and three in
`test_ug_configure_antigravity.py`. Headless runs use `agy -p --output-format stream-json`; the
file task requires a finished `read_file` step on the fixture and the value in the `result`
event, every logged model request on ug's loopback proxy (`/ai-gateway/gemini/v1beta/models/`)
with gateway authentication, and no Databricks credential on disk. UG passes its resolved
default model explicitly to Antigravity on bare launches. Every headless launch saves
`antigravity-requests.json`, including nonzero exits and timeouts. The explicit-model case picks
a second discovered `system.ai.gemini-*` model and requires every request to name its
Antigravity name (`gemini-3.8-flash`), launched through the `ug agy` alias; that is the agent's
request, not the gateway's destination. The non-Gemini case launches a discovered Claude or open
model and requires every request on the Chat Completions route (`/ai-gateway/mlflow/v1/`). Two
journeys use the Gemini Enterprise MPS below: one
launches `--provider` with `--model` for each listed target and requires that launch's requests to
name it; the other picks External Models in `ug configure`, answers the start-model prompt an
allow-all service gets (it declares no targets), and completes a bare launch on that model.
The MCP case registers `system.ai.web_search` with `ug mcp add` and pins
`system.ai.gemini-3-8-flash`, checking the model in Antigravity's request log. Its prompt points
the native file reader at the server's generated tool definition and instructions, avoiding
shell-based directory discovery that headless permissions deny. It requires a successful native
`call_mcp_tool` for the exact server, `web_search` tool, and query, plus an official Databricks
URL shared by the returned search output and final answer, ignoring surrounding Markdown
emphasis and inline-code markers while preserving the URL's path, query, and fragment.
Search ranking and wording are not asserted. This replaces the SQL digest task; SQL execution
is no longer covered by this case.
Denied actions, empty answers, tool errors, and provider errors still fail.
The skill case places a user skill in
`~/.agents/skills` and requires its code word. Headless Antigravity cannot answer permission
prompts, so those two cases start from the user's own `permissions.allow` rules
(`mcp(system-ai-web_search/*)`, `read_file(*)`), which ug must leave unchanged. The TUI journey picks
Antigravity in `ug configure`'s agent picker, answers first-run color-scheme, terms, and folder
trust screens through visible choices, and reads the answer from a finished agent-response step
(type 15 on 1.4.9) in Antigravity's SQLite conversation store (`utils/agents/antigravity.py`); the
revert journey checks the user's own skills.json (including an entry added after configure) and
MCP server survive `ug revert`. Not covered: UC skill download into the declared directory, a
TUI `/model` switch, and Windows (no Antigravity gateway build).

VS Code Copilot Chat has four live journeys in `test_ug_configure_copilot_vscode.py`. VS Code has
no ug launch command: `ug configure --agents copilot` installs ug's extension when `code` is on
PATH. The configure journey runs it twice beside a developer's own `settings.json`, checks VS
Code's `code --list-extensions` and the installed extension's `ug-config.json` (workspace, sign-in
command, the Claude and GPT test models on the Anthropic Messages and Responses wires), checks no
bearer is on disk, then requires `ug revert` to remove the extension and leave the settings file
byte-identical. The chat journeys launch the pinned VS Code on a private Xvfb display with
its DevTools port open, and Playwright reads and clicks the real window (`utils/vscode.py`).
The model picker opens through its visible primary button's native Enter handler, avoiding
pointer interception by a neighboring control's tooltip. Other controls retain mouse clicks,
and the short action timeout still lets the harness resample a changing screen.
Nothing is seeded: each journey answers the first-launch onboarding with "Continue without Signing
In", closes the Welcome editor, trusts the folder from the model picker, turns on the bundled
Copilot Chat with the picker's "Add Models..." or ug's "Turn On Copilot Chat" notice, whichever
is on screen first (both open the Language Models editor, which it closes, as often as one opens,
including one already open on the first read after the last one closed), and picks a model by
its label in the picker. `../test_integration_vscode_picker.py` covers that second editor
offline. The picked model has to hold for a few seconds, since ug's extension switches the chat
to its default model once Copilot Chat is on. The reconfigure journey's reopened window also picks its model
from the picker's rows (`from_picker`): the Copilot session drops the extension's own model id on
send and asks for a GitHub sign-in until the extension swaps in the session's copy, which the
session lists some seconds later and the picker lists only once it has it. The chat must be a Copilot session (Copilot Chat's
agent host, which the pinned VS Code opens by default, also signed out). That session shows
nothing when it can run on the added models, only a sign-in notice when it can't, so the pick
also waits a few seconds with no such notice, and holds again from when the session starts, which
can open the second editor after the first hold. Each window records its actions
and every change of the recognized screen (`<name>-states.json`). Playwright connects once the
window's DevTools page target exists, and connects again if that connection misses the workbench.
An answer without the file's value also keeps the tool results and the last response of its turn
(`missed-answer-<model>.json`).
On Windows the window runs in a job object, so closing it ends every VS Code process, including
ones whose parent already exited, before the bearer check reads the home.
Every step acts on one recognized screen; an unknown screen, an unexpected dialog, or a tool
confirmation that asks for approval fails (a finished tool call's collapsed row asks for none). The switch journey asks Agent mode to read a `FileTask` file on Claude, then
picks the GPT test model and reads a second file, and checks no bearer is on disk after the window
closes. The provider journey
configures `--provider` with the OpenAI MPS below and requires the provider service header and
the OpenAI Responses route (`/ai-gateway/openai/v1/responses`) on every request; it shows the
request named the service, not which backend served it. The reconfigure
journey completes a Claude turn, quits VS Code from the keyboard, reconfigures to the OpenAI MPS,
reopens the same profile, completes a turn on the service's model with its header, and then
requires the picker's search to find no workspace Claude model. Configure points ug at a
recording forwarder, so each turn's requests must reach the expected route
(`/ai-gateway/anthropic/v1/messages`, `/ai-gateway/mlflow/v1/responses`) for the picked model, with
ug's User-Agent naming the Copilot Chat version bundled in that VS Code, and get a non-empty HTTP
200. The answer must contain the file's value, and the Copilot session's saved events
(`~/.copilot/session-state/*/events.jsonl`, read by `utils/agents/vscode.py`) must record the
Databricks model, a tool call, the value in the assistant's own text and no error, matched to each
turn by its prompt (every chat journey). Not
covered: GitHub sign-in or a Copilot seat, Copilot Chat's Local agent and other harnesses, what the chat
shows for a model that went away after a reconfigure, MCP, skills, OTel, and macOS.

The managed saved-config journey installs `/etc/unitygateway/managed-settings.json` through real
configure, checks root ownership and readable modes, and checks the user-owned
`~/.ucode/refresh_ts.json` record has a `published` outcome and no timestamp. Two launches then
replay the saved config without changing that record or the installed policy bytes, inode, mtime,
or ctime. Unit/component tests
cover configure-only elevation, non-root read-only launches, IT guidance, removal, and
metadata-only drift. Root/non-root packaged-writer checks in a disposable Linux container are
component evidence, not live MDM provisioning or Claude/Codex launch evidence. Running the full MDM
bootstrap and agent journey still requires explicitly selected workspace provisioning credentials.
The foreign-workspace journey configures through the public CLI, then verifies that bare ug,
Claude, and Codex reject a different `--workspace` with dry-run/skip-preflight without changing
machine policy, user state, or refresh metadata. It uses the `managed_workspace_default` fixture and is implemented but not locally run; unit
regressions cover workspace-authoritative refresh and pending-hash warning suppression.
The credential-free disposable-container harness passes real installed-CLI mismatch rejection
as UID 10001; it does not replace the unrun real-workspace configure journey.

## Shared agent helpers

`utils/mcp.py` refreshes Codex's static `/mcp verbose` inventory while servers
are starting, within a single 120-second deadline. It still requires both connected
servers and their exact tools; the CUJ then calls both tools and verifies their receipts.
Offline checks in `../test_integration_terminal_screen.py` cover stale startup snapshots,
connection/tool failures, and permanent startup. They do not establish live MCP coverage.

`utils/agents/claude.py` and `utils/agents/codex.py` own the existing native answer
parsing, session paths, and child-session detection. `utils/evidence.py` dispatches
through them without changing existing journey commands or completion assertions.
Claude child answers include sidechain `SubagentHandback` messages, which newer
Claude versions use instead of final text blocks; parent handbacks remain excluded.

## Run a specific combination

Prerequisites: Python 3.12+, uv, and Node/npm. Live runs also require Databricks
CLI 1.17.0. Windows drives TUIs through ConPTY (pywinpty) and supports the explicit
headless subset described below. The runner installs the requested agents into a new
npm prefix and ug into a new virtualenv. Pytest, the recorder's pinned `httpx`, and,
for live runs, the PTY/screen libraries (pexpect and pyte) live in a different
virtualenv, so they cannot accidentally
supply a missing application dependency. No packages are installed into your
existing agent installations or checkout's `.venv`.
CI pins Databricks CLI 1.17.0 in the live and managed integration lanes. The
runner's isolated `PATH` exposes that selected CLI, so skills journeys meet ug's
CLI minimum without falling back to another version installed on the machine.
Native live runs refuse existing machine-wide Unity Gateway/Claude/Codex configuration, which
could override the selected workspace even with a fresh home. Use a clean VM
in that case; the runner never edits or bypasses those managed settings.

Use the existing e2e workspace and its `DATABRICKS_BEARER` credential. Locally,
`--profile YOUR_PROFILE` can mint a bearer for an explicitly selected profile.
No profile or workspace is selected automatically. The default test selection is `live` (all live CUJs).

```bash
export UCODE_TEST_WORKSPACE=https://your-existing-e2e-workspace

python3.12 scripts/run_integration.py \
  --ug-version checkout \
  --claude-version 2.1.323 \
  --codex-version 0.156.0 \
  --profile YOUR_PROFILE
```

`checkout` builds a wheel and installs it with fresh consumer dependency
resolution. **It does not use `uv.lock`.** This exercises the install path that
caught the tomlkit discrepancy in #496. To reproduce a user's release, pass its
exact distribution version instead, e.g. `--ug-version 0.1.0+f7b4b97`; this resolves
`unity-gateway==VERSION`. Use `--ug-wheel` with an archived wheel to reproduce a
legacy `ucode` distribution. Use
`--default-index` for the Python index that contains that release and `--npm-registry`
for an npm mirror if public npm is unavailable. Older releases that only
provide the `ucode` command require `--entry-point ucode`.

Select one agent by providing only its version. Exact agent versions are
required; floating `latest`, caret, and tilde versions are rejected. Hosted provider CUJs use the workspace's configuration and need no model input. Cases that
exercise explicit model arguments use a real `system.ai` model already discovered
by `ug configure`, recorded in that case's `model.json`. Optional `--claude-model`
`--codex-model` and `--opencode-model` overrides reproduce a particular model-related failure.
Explicit Codex cases prefer `system.ai.gpt-6-luna` on both Linux and Windows; Copilot's
GPT file tasks use the same model. The Codex and Copilot tracing fixtures also select it.
The OpenCode GPT case picks from the `openai` bucket that configure stored for OpenCode and
prefers the same model.
For that case, `--opencode-model` / `UG_INTEGRATION_OPENCODE_MODEL` must be a GPT model.
OpenCode is opt-in: pass `--opencode-version` (for example `1.18.31`) to install and select it.
Copilot CLI is opt-in the same way: pass `--copilot-version` (for example `1.0.106`).
Antigravity CLI is not on npm: pass `--antigravity-build` with the exact `<version>-<build id>`
from Google's release manifest (for example `1.6.4-4620199824064512`, pinned for Linux x64 CI).
For a build/platform without a pinned checksum, pass `--antigravity-sha512` from its official
release manifest. The runner downloads that archive for the host platform into the run directory,
records its URL and SHA-512 in
`versions.json`, and sets `AGY_CLI_DISABLE_AUTO_UPDATE=true` in the runner and isolated test
sessions. Antigravity requires the literal `true`; `1` leaves background updates enabled
([upstream documentation](https://antigravity.google/docs/cli/troubleshooting/#resolve-self-updater-locks-and-failures)).
VS Code is not on npm either: pass `--vscode-version` (for example `1.147.0`) together with
`--copilot-version`, since ug sets VS Code up as part of the Copilot setup and would otherwise
install an unpinned Copilot CLI. The runner downloads the Linux x64 or Windows x64 archive from
VS Code's update service, checks it against the SHA-256 pinned in `VSCODE_SHA256` (or
`--vscode-sha256`), extracts it whole, puts its `bin/code` (`bin/code.cmd`) on the test PATH, and records the URL, digest, and the bundled
Copilot Chat version in `versions.json`. Pinning VS Code pins Copilot Chat. On Linux the chat journeys need
`Xvfb` on PATH; on Windows they use the runner's desktop session. They install Playwright into the test environment; they use no Playwright browser.
The runner still fails if an agent's version changes during the suite.
`../test_integration_contract.py` checks that isolated sessions use this documented value,
including when the caller supplied `1`; this component check does not run the native updater.

```bash
# Constrain the suspected dependency while keeping the real CLI and gateway.
python3.12 scripts/run_integration.py \
  --ug-version checkout --claude-version 2.1.323 --codex-version 0.156.0 \
  --claude-model YOUR_CLAUDE_MODEL --codex-model YOUR_CODEX_MODEL \
  --opencode-version 1.18.31 --opencode-model YOUR_OPENCODE_MODEL \
  --profile YOUR_PROFILE --dependency tomlkit==0.14.0 \
  -- -k 'app_server or app_help'
```

Repeat with `--dependency tomlkit==0.15.1`, or run without constraints to test
what a new consumer gets today. Several `--dependency` options can be supplied.
Constraints incompatible with the selected ug release fail installation.

For package-only validation without credentials:

```bash
python3.12 scripts/run_integration.py \
  --ug-version checkout --claude-version 2.1.323 --installation-only
```

This explicitly selects only the installation checks; it does not claim a live
integration pass. Requested live checks fail when credentials, binaries, models,
or capabilities are missing. There are no capability-based skips or retries of
failed model tasks. A failing historical version should remain a failing result.
The installation-only path also runs natively on Windows, using the installed
`ug.exe` and `ucode.exe` entry points. Windows also supports `--headless-only`:
it selects the existing prompt-argument journey for each requested agent, with
real configure, launch, and a completed file-reading task through the gateway.
Supply the existing e2e workspace and bearer (or an explicitly selected profile),
just as for a POSIX live run. This is not TUI coverage. Windows live PTY/TUI
journeys, managed settings, and signal behavior remain outside this subset.

```powershell
python scripts/run_integration.py --ug-version checkout --claude-version 2.1.323 --headless-only
```

Use `--codex-version 0.156.0` instead of or alongside the Claude version to test
Codex. Headless selection uses exact test node IDs, so unrelated POSIX-only
modules are not collected. Missing prerequisites and failed tasks still fail.

Installation checks also invoke both `ug` and `ucode` auth helpers using the public
bearer override and drive their real local web-search MCP handshake/tool listing.
These assert protocol stdout without stripping ANSI escapes and make no workspace
requests. `ucode smart-router-describe` is checked the same way, with and without a
routing selector. The live Hosted configure journeys additionally execute the actual `ug`
auth helper written into each agent's configuration before completing a real TUI task.
The Claude journey also opens `/model` after a plain `ug claude` launch, requires
its native gateway cache to contain `system.ai` models, and checks that a discovered
model appears in the picker. No managed config, provider, model location, discovery
flag, or inherited discovery environment variable enables this path. This runs with
the pinned Claude version (currently 2.1.323 in CI).

Desktop credential-helper coverage remains in `../test_desktop_auth.py`,
`../test_desktop_auth_cli.py`, and `../test_file_lock_cross_os.py`. These component
checks cover token-only stdout, explicit workspace/profile arguments in plain and
ANSI-colored parser errors, browser gating, cancellation, and bounded lock/login
waits. Recovery checks also cover token recheck before browser login, lock release,
the shared deadline, and network/CLI failures at each recovery stage. Invalid token
output stays out of helper errors and streams.
Shared CLI discovery checks pin the newest absolute binary through recovery and
reject a missing CLI before token fetch or browser login.
`../test_databricks.py::TestDatabricksCliResolution` also checks macOS Homebrew and
user-local discovery with a Dock-style PATH, preserving an existing
PATH installation and leaving other platforms unchanged. A Desktop auth component
case checks token fetch through the resolved user-local binary. Filesystem/version
or auth subprocess boundaries are controlled; native Dock launch remains untested.
They replace external authentication and do not establish native Desktop
GUI or browser-login coverage; this integration suite does not launch Desktop.

`../test_claude_desktop.py` exercises real temporary profile, shared metadata,
and previous-selection files. Coverage includes the fixed reserved UUID, complete
replacement without ownership records (including malformed profiles), repeat configure,
workspace/profile switches, deleted-profile recovery, labels, and preservation of
unrelated profiles and metadata. Revert deletes the reserved profile even after edits
or without selection state. Selection tests restore a still-existing previous profile
or preserve a later unrelated selection without leaving a dangling appliedId.

Injected failures at every profile, metadata, and selection-state write boundary verify
exact-byte rollback, including malformed pre-existing UG profiles. Concurrency checks
reject changed snapshots. Desktop-only lock-timeout tests preserve files and close
unacquired handles. Paths use temporary homes across simulated macOS, Windows, and Linux,
including relocated/default Windows Local AppData, missing apps, invalid paths, creation
failures, and parent-metadata preservation.

Rendering tests cover the exact profile fields (manual import enabled, no `_comment`),
complete model IDs, order/duplicates, literal helper arguments, and copied headers. Omitted optional fields
are removed on replacement. Shared managed-header parsing retains its pre-Desktop behavior;
the extra header-validation tests were removed with that out-of-scope parser change.
The default-model warning assertion was removed because that limitation is documented
instead of returned as a runtime warning.
Obsolete baseline restoration, edit preservation, ownership/migration, and workspace
canonicalization tests are replaced by reserved-file replacement/deletion coverage.
Reconfigure tests remove the legacy `_comment` field while preserving unrelated profiles,
metadata, and previous-selection state, and verify subsequent configure is a no-op.
Existing CLI URL normalization is unchanged. Native Desktop activation,
GUI/helper/browser behavior, project and chat import, and inference remain untested
by these component checks; they do not establish native Windows or Linux support.

`../test_file_lock_cross_os.py` tests the shared timeout mechanism used by Desktop:
real contention, preserving the holder on timeout, and successful acquisition after
release. New lock-wait limits are scoped to Desktop profile updates; existing
non-Desktop callers retain their prior behavior. These are component checks, not
native browser-consent coverage.

`../test_desktop_setup.py` separately exercises configure/refresh/recovery,
successful setup without the default-model warning, recoverable setup failures that still warn,
dry-run, and revert using native path resolution under temporary homes on simulated macOS,
Windows, and Linux, without replacing the path resolver, including
host-native absolute helper paths with spaces and missing-app checks before
authentication/discovery. Revert without a UG profile preserves existing files.
These checks do not launch the Desktop GUI or its credential helper.
They also cover CLI profile labels, workspace switches with a fixed UUID, and
configure/revert warnings that preserve profile and selection-state files on lock timeout.
An existing reserved UUID without records is replaced on configure and deleted on revert;
these remain filesystem component checks.
CLI revert clears workspace state even when Desktop cleanup fails. A component
regression invokes the Typer CLI and checks that a lock failure returns exit code 1,
emits one warning and a failed Desktop summary, and preserves profile and selection
files. Retry restores the previous selection without workspace state and returns 0;
a repeated revert also returns 0. This does not establish native Desktop coverage.

The component fixture keeps both Desktop profiles and Cowork account discovery in its temporary directory.
`../test_cowork_plugin.py` covers Cowork-root discovery, generated plugin contents,
scoped Claude plugin commands, install/update selection, PAT/custom-OAuth behavior, and
owned-file cleanup. It checks bounded skill descriptions and full connector lists for both
Code and Cowork. A frozen fixture verifies that both default and explicit Cowork generation
retain discovery and the user-retry fallback when tools remain unavailable. Generated-skill
assertions require the startup-readiness caveat, no startup sleeps, and no login solely because
an authentication tool is visible; model compliance remains unverified by these component checks.
Alias checks cover short UC names, unchanged proxy routing, custom-name
preservation, order-independent collisions, and repeated replacement of old keys.
Manifest checks require the `ug` name and display name in both manifests.
Legacy-registration component checks cover replacement after successful install/update,
preservation on install failure, scoped cleanup, and unrelated-plugin preservation.
`../test_desktop_configure_cli.py` covers managed orchestration and cleanup, retaining native
connectors after discovery errors or rate limits, and applying replacements/removals despite
failed skill downloads. Profile component tests limit fallback to the same workspace,
including workspace selector headers. These are mocked component checks; the integration suite does not launch Cowork,
connect a plugin MCP server, discover its deferred tool, or run a task through it.

`../test_mcp_proxy.py` covers persistent OAuth U2M authentication-tool discovery, explicit
reauthentication after success/cancellation, refresh and task retry over in-memory MCP
streams, and renewed discovery-auth failures. Authentication-error responses explicitly require
sign-in in the tool description; successful discovery or login clears that requirement while
keeping the recovery tool available. Failed metadata lookups remain retryable, and
discovery and unrelated replies continue during interactive login. Metadata/pagination and
upstream tool names are preserved. A fresh listing that removes upstream `authenticate`
restores local recovery, while continuation pages preserve ownership from earlier pages.
PAT/non-U2M discovery, permission errors, and policy URL
elicitation stay unchanged. `../test_databricks.py` returns `False` for unsupported services
and failed requests; later operations look up metadata again. `../test_cowork_plugin.py` also checks generated
sign-in/retry guidance. These component tests replace external login and do not establish
native Cowork browser recovery.
Generated-guidance checks include one sign-in attempt for access/IP denials and stopping
authentication retries if the denial persists. They verify the instructions, not model compliance.
The separately selected `../connector_behavior/` suite tests model compliance using a real Claude
model and synthetic connector tools: available Slack tools despite a stale notice, deferred tools
found through discovery, and missing tools prompting a retry-later response without sleeps or
startup polling. A visible authentication tool must not trigger login by itself; an explicit
sign-in requirement must trigger one login followed by task completion. These replace the old
fixed-wait scenarios. Code cases require sign-in before
cached Gmail tools are called, with native HTTP CLI login or proxy authentication. Successful
sign-in resumes the task; cancellation stops without a service call. CLI results are synthetic;
these cases do not establish native Desktop OAuth, Gmail, sleep/resume, discovery, or proxy
reconnection coverage. Run instructions and explicit
workspace/profile/model requirements are in `../README.md`.
Gmail/Calendar component regressions cover service-scoped login URLs in failed tool results
and structured login elicitations: automatic sign-in, one request replay, cancellation,
persistent failures, and unrelated replies during login. Direct URL-matcher tests reject
other services/hosts and malformed URLs, with representative bridge pass-through cases for
both error forms. Success results, unsupported services, failed
metadata lookups, PAT profiles, and policy or mixed challenges stay unchanged.
Discovery login elicitations expose `authenticate` without starting login. No live signed-out
Gmail/Calendar operation or native browser flow was exercised by these component tests.
HTTP 401 component coverage verifies no connector login during initialization, discovery,
notifications, or background requests. Actual tool-call 401s can open connector login;
PAT mode, malformed requests, and other HTTP failures do not open it. Async HTTP-client
cases replace only external network/login boundaries and verify identical request bodies.
They do not establish native logout/relogin behavior.

`../test_mcp_connection_login.py` substitutes browser, HTTP, and clock boundaries to check
workspace sign-in URL construction and polling the selected CLI user's credential. Pending,
FAILED, and 404 states keep waiting; transient errors can recover; denied/malformed states,
workspace-token failures, and timeout fail. A blocked browser retains the manual URL.
Success requires ACTIVE; browser launch alone is insufficient. Proxy coverage combines
this browser flow and replay, preserving the profile and token
memo. These are component tests; live provider sign-in, popup behavior, and native
Desktop/Cowork recovery remain unverified.

`../test_cowork_skills.py` adds component coverage for user-downloaded skills reaching
the current workspace's plugin and refreshing on named, schema, and picker add/update/remove
commands. It preserves managed skills and excludes project-local, other-workspace, and
user-authored skills. These checks substitute skill APIs and the native plugin CLI;
the integration suite does not validate native Cowork skill discovery or invocation.

CUJ1 requires the complete static Desktop inventory, including its configured GPT routes,
with non-Claude models encoded as dotted numeric IDs and Claude names preserved. Desktop
labels must match the live catalog, independently of Claude Code's static picker labels.
CUJ2 verifies provider target handling and CUJ3 verifies
numeric custom-service IDs and full entity labels alongside the existing metadata/reader MCP
registrations, while the CLI catalog/picker keeps its legacy IDs. The custom-service lifecycle
exercises interactive location selection and reconfiguration.

Model-source tests locally encode only non-Claude `system.ai.*` canonical and legacy IDs for
GPT and OSS, while preserving Claude names and existing custom/provider behavior. Static
custom-service cases cover workspace/schema aliases and raw fallback; provider cases retain
labels, duplicate-label fallback and context metadata. Both MDM writers cover repeated static
custom-service configuration with and without advertised aliases. The checks cover
inferred GPT `[1m]` hints outside the payload and exact routing for literal custom-service suffixes.
Static allowlists preserve selection and never gain catalog models. Tests preserve
ordering, duplicates, labels, input lists and disabled live discovery. No new header or server
advertisement is required; new hosted aliases require the backend decoder and workspace alias gate.
Component checks do not establish native inference or which model backs a service.
The lifecycle journey compares the entire mixed inventory against the catalog's expected
Desktop IDs rather than requiring Claude IDs to be aliases. Native Windows and macOS
runners translate canonical requested names using the independent evidence helper. Model
evidence ignores synthetic recovery records, rejects missing or mismatched real response
identities, and includes the verified models in file, skill and MCP results.
Dated Claude IDs normalize to the same undated version. All native CI jobs enable this
check; extra macOS file-task legs use hosted GPT and OSS aliases. The custom-service
journey takes its expected ID from the live parent catalog, retaining the advertised alias
or raw ID instead of constructing an alias unconditionally.

Model-label component tests require custom UC services outside `system.ai` to use their
full entity names without gateway alias prefixes, including static lists and services
with the same backing-model display name. Provider and system models retain catalog
display names in `labelOverride`. Tests preserve
decoded model identity and order/duplicates, and readable fallback labels for missing/empty names
or display names that echo the routing ID.
Cases include Anthropic release IDs, Bedrock regional/global IDs, Mantle-style IDs,
and Databricks/UC names. Distinct IDs with colliding labels show full IDs, including
collisions between catalog and fallback labels. Static managed lists retain their model
selection and get fallback labels even when discovery fails. Repeat configure refreshes
catalog labels or restores fallback labels. Source lists/maps remain unchanged.
These checks use temporary files on simulated platforms, not the native model picker.

Desktop OTEL coverage remains in `../test_claude_desktop.py` and
`../test_desktop_setup.py`: native settings follow Claude's tracing flag for both
model sources on simulated macOS, Windows, and Linux. Component checks cover the
collector base URL, protobuf protocol, refreshing `.sh`/`.cmd` helpers without
persisted tokens, quoting, repeated native helper execution with rotated bearer
overrides, Unicode and trailing-backslash arguments, Windows UTF-8 selection,
JSON-only stdout/failures, repeat configure, workspace changes,
disable/re-enable, helper-byte/permission rollback, and revert preserving unrelated
telemetry. Revert cleanup also covers a removed native library or application-data
root without recreating Desktop directories, plus rollback and retry after cleanup
failure. Byte-writer component cases check explicit permissions independent of
contents, unchanged JSON formatting, helper execute-permission repair, and
atomic-replacement failure cleanup. This suite does not launch
Desktop or establish native export, open-session token refresh, or trace ingestion.
See `../../docs/claude-desktop.md` for native validation steps and auth limits.

## Test layout and format

All user journeys are top-level tests. There is no separate regressions category:

```text
test_ug_configure_claude.py             # Databricks Hosted and Anthropic MPS
test_ug_configure_codex.py              # Databricks Hosted and OpenAI MPS
test_ug_claude_custom_oauth.py           # CLI custom-OAuth launch, profile, and managed helper
test_ug_codex_custom_oauth.py            # CLI custom-OAuth launch and profile
test_ug_claude_headless.py              # script prompts, models, caller settings
test_ug_claude_relayed.py               # relayed session: subscription + Databricks-hosted models
test_ug_claude_tracing.py               # Claude OTLP export reaches the configured trace table
test_ug_codex_headless.py               # script prompts and model arguments
test_ug_codex_relayed.py                # access-token login and simple ChatGPT-relay inference
test_ug_copilot_headless.py             # Copilot via the session proxy: Claude + GPT tasks, no token on disk
test_ug_copilot_lifecycle.py            # Copilot refresh after revocation, sign-in expired, configure/revert, upgrade
test_ug_copilot_models.py               # Copilot model registry: Claude then GPT, GLM/Kimi/DeepSeek, Grok/Qwen/Ergo, unknown model, TUI /model switch
test_ug_copilot_providers.py            # Copilot via Model Provider Services: Anthropic, OpenAI, Azure OpenAI, Foundry, Bedrock allow-all; relayed refused
test_ug_copilot_model_location.py       # Copilot on a Unity Catalog model location: fresh --model-location file task
test_ug_copilot_mcp.py                  # Copilot MCP: ug mcp add, tool call, ug mcp list, revert keeps the user's server
test_ug_copilot_tracing.py              # Copilot CLI OTLP export through the session proxy reaches the configured trace table
test_ug_antigravity_headless.py         # Antigravity via ug's proxy: file task, --model (ug agy), non-Gemini --model, Gemini MPS targets, MCP SQL tool, skill dir
test_ug_configure_antigravity.py        # Antigravity: configure picker + TUI task + reopen; External Models picker; revert keeps user files
test_ug_configure_copilot_vscode.py     # VS Code: extension configure/revert; Copilot Chat Claude -> GPT, an MPS, after a reconfigure, all in the real window
test_ug_codex_tracing.py                # Codex OTLP export reaches the configured trace table
test_ug_claude_commands.py              # command help forwarding
test_ug_codex_commands.py               # command help and parser error forwarding
test_ug_codex_app_server.py             # actual client/server initialize exchange
test_ug_smart_routing_hooks.py           # live hook contract plus skill-driven subagent toggles
test_ug_codex_v2_routing.py              # exact native v2 assignments and routed child execution
test_ug_configure_claude_lifecycle.py   # repeat setup, revert, rejected credentials
test_ug_configure_claude_desktop.py     # Desktop lifecycle, system.ai/relay inference, installed Cowork MCP; no GUI
test_ug_configure_codex_desktop.py      # stubbed managed Codex desktop catalog pointer, no GUI
test_ug_codex_desktop_macos.py          # macOS GUI: inference plus a local skill invoking real MCP web_search
test_ug_codex_desktop_windows.py        # the same journeys on Windows through UI Automation
test_ug_configure_claude_workspace_switch.py # real skills MCP cleanup across two workspaces
test_ug_configure_codex_lifecycle.py    # repeat setup, revert, rejected credentials
test_ug_configure_opencode_lifecycle.py # revert after a launch leaves no config or token for a new user
test_ug_configure_scope.py              # files written by default, --user, UG_SKIP_OS_SETTINGS, --global; launch after each
test_ug_claude_managed_model_discovery.py # Claude MPS policy cases (claude_mps.json)
test_ug_codex_managed_model_discovery.py  # Codex MPS policy cases (codex_mps.json)
test_ug_claude_model_discovery.py       # unmanaged scenarios 9, 11, 13
test_ug_codex_model_discovery.py        # unmanaged scenarios 10, 12, 14
test_ug_configure_managed.py            # stubbed static model list/catalog pointer, no agent selector, saved-config replay, --user best-effort apply
test_ug_configure_managed_models.py     # stubbed model sources, smart-routing banner, Codex fallback metadata
test_ug_configure_managed_mcp.py        # stubbed managed MCP list
test_ug_configure_skip_installs.py       # --global --mdm --skip-installs with agents hidden, then installed; settings written, nothing installed; needs both CLIs
test_ug_configure_managed_skills.py     # stubbed managed skills: download, coexist, reconcile away
test_ug_configure_managed_lifecycle.py  # none -> A -> B -> MPS -> none: reconcile, clear on MPS/no-config
test_installation.py                   # fresh installed package
utils/                                # process/terminal/evidence helpers and Docker files
```

`conftest.py`, `pytest.ini`, and this README stay at the suite root for pytest
discovery and run instructions.

Each test has a `Scenario:` / `Expected:` docstring and shows its own public
configure command, launch, user action, and assertions. Shared code only handles
process/terminal mechanics, evidence, and cleanup. Fixtures supply an isolated
session and credentials; none manufacture or configure application state.

ug no longer runs a post-configure agent probe, so no CUJ validates; each
journey still requires its own completed interactive task or command assertions
(the deprecated `--skip-validate` flag is accepted as a no-op where older
journeys pass it). Tests disable optional Databricks AI Tools and retain
`--skip-upgrade` as a deprecated no-op for compatibility. UG only upgrades
agents below its required minimum; before/after version checks still enforce the
selected versions. Fable, subset selection, and required-update policy are covered
by unit/component tests, not dedicated live journeys. Tests use real onboarding
and trust choices, without seeded acceptance or disabled agent sandboxing. If a
routed child asks to locate the random fixture beneath the disposable project,
the terminal driver accepts that exact read-only command through Claude's real
permission dialog; any broader permission request fails immediately.

Codex boot waits for the prompt's model/directory status line before typing. Its
startup draft may appear before hook review; the driver handles that review through
the visible trust choice and starts a fresh readiness interval after onboarding.
Offline PTY checks in `../test_e2e_cuj_helpers.py` cover the 0.154/0.165 layouts and
delayed hook review, without running native agents or model requests.
Captured-screen checks in `../test_integration_evidence.py` accept up to six blank
or ASCII/box-drawing border lines between the input prompt and project footer.
Numbered choices, missing/wrong-project footers and intervening text remain rejected.
Offline PTY checks retain hook review even over a visible ready screen. These checks
do not establish a live latest-agent pass.

A fixture file contains an unpredictable value absent from the prompt. Success
requires an assistant answer in the real agent transcript containing that value,
plus normal TUI exit. Codex evidence requires its task-complete event.
Interactive first-prompt routing through `first_prompt_and_subagent_no_orch_v0` is covered by
the managed_fixture smart-routing banner journeys below for both agents. The subagent routing command journeys drive the real
installed Claude mod command and Codex hook with native payloads against the live router. The
Codex hook checks the offered model slugs against ug's dashed-to-dotted native slug mapping. The
subagent-only TUI journeys additionally spawn three native children in one real session,
invoke the installed Smart Router skill to turn routing off and back on, and require the
native model/rationale row (Claude) or subagent banner (Codex), plus a correlated
live decision only while routing is enabled. Plugin-refresh survival and native
daemon/background dispatch remain deferred. CUJ4 covers interactive explicit-model
bypass. Plugin generation and launch arguments are covered
by component tests in `../test_claude_smart_routing_v2.py`, not by a live registration journey.

Exact candidate-model and router-name preservation in decision logs has component
coverage in `../test_claude_smart_routing_v2.py`; this suite does not assert those fields.

PATH conflicts for the Smart Router skill have subprocess/component coverage in
`../test_smart_router.py`: the skill uses the launching interpreter despite a different
`ug` first in PATH. The live journeys above do not inject a second installation or
establish PowerShell command execution.

The toggle journeys retain the legacy routing-only and orchestration cases and add each of
the three subagent-only `SMART_ROUTER_CONFIG_VERSION` presets. They require only `smart-router`
for routing-only cases, and both `smart-router-orchestrator` and `smart-router` when orchestration
is enabled. Claude checks each local mod confirmation and the recorded `smart_router_recipe_name`
on the following calculation's real gateway requests. Codex verifies saved session controls,
a new CLI confirmation in native tool-result records, and a completed answer to the
following calculation. Skill toggles finish normally without interrupting the main turn.
If Codex requests permission to read the controls, the driver approves only the exact
public toggle command through the native dialog, leaving the sandbox intact.
Offline cases in `../test_integration_evidence.py` cover wrong commands, non-local
environments, and incomplete dialogs, including stale confirmation text. Session-control
checks in `../test_smart_router.py` verify that denied reads and raw or wrapped write
failures leave controls unchanged. Permission failures request native approval;
full-disk errors retain their own diagnostic. These checks do not simulate a native approval.
Collapsed terminal output is allowed; the answer need not repeat the CLI's exact wording.
Each following child still verifies whether a routing decision occurred.
Codex launch routing is covered by the initial phase of
`test_smart_router_skill_turns_codex_subagent_routing_back_on`, using the same legacy
and preset cases as the former launch-only test. The separate off-before-first-child
journey remains because it covers disabling before any child has been spawned.
With orchestration enabled through legacy flags or a preset, both routed Codex children must show
`[orchestrator on]` in their own subagent banner. The managed default is
`subagent_orch_v0_router_policies_v3`, which shows the child's model row, so its Claude and Codex journeys wait for
that row as every other version does, alongside the audited decision and recorded gateway traffic. Codex's version-aware
journey covers old-version fallback and
supported-version routing; a separate routing-lane journey requires the supported behavior. Claude shows the selected
model and rationale from each child's audited decision.
Their off-phase child is an explicit user-requested delegation;
these journeys do not establish automatic orchestration behavior. Root-only
activation, compaction, retained skills in ineligible sessions,
role-contract preservation, and isolation from legacy preference files
lack dedicated regression coverage. The native v2 journey covers a pre-existing
observer hook alongside UG's hook and normal TUI trust. Other hook combinations
remain uncovered.

Preset parameterization augments only routing hooks, skill toggles, and first-prompt routing;
their original legacy-env cases remain, and the Claude skill toggles add a managed-default case in
which `smart_routing.enabled` alone routes Claude subagents with Smart Router Orchestrator and no
first-prompt wrapper starts. Codex's managed default has two launch journeys.
`test_smart_router_managed_default_matches_codex_version_at_launch` reads the actual native
version. Before 0.171.0 it declines the offered upgrade, requires a warning, and
completes native child work in the same launch without routing skills or an explicit
disable flag. It also verifies the installed version is unchanged. On supported versions it instead requires
both skills, a completed routed child and parent answer, and a correlated decision. This keeps
the same journey valid for pinned, latest-agent, and explicit-version runs. `test_smart_router_managed_default_routes_supported_codex_at_launch`
runs in the routing-capable Codex lane and requires both skills, a completed child and parent
answer, and a correlated routing decision. Its recipe is temporarily pinned to
`m2-r315-quality-20260929`. Automatic fallback for subscription relays and unknown versions
has no live journey. The skill toggles' legacy-env cases load the `_off` copy of the
workspace's routing fixture (`claude_smart_routing_off.json` or `codex_smart_routing_off.json`): the same models without `smart_routing`, because managed
smart routing overrides individual routing env vars.
Claude's toggle variants run in the scheduled **advisory** workflow (`integration-advisory.yml`, every
six hours on `main`), not in required CI: their first-attempt pass rates on main were 88%
(Linux) and 86% (Windows) between 2026-11-30 and 2026-12-03, below the required lanes'
standard. `scripts/run_integration.py` deselects the `advisory` marker centrally.
Their assertions are unchanged.
Explicit-model selection, command forwarding, app-server initialization, and catalog fallback
retain their original legacy flags and on/off coverage; preset-specific behavior there is not
covered.
`test_ug_codex_v2_routing.py` also launches the real Codex TUI with
`--enable-smart-routing -- --model VALUE`. The live journey correlates every
`routes:select` request with its HTTP 200 response and routing decision; the request for
the delegated assignment carries the complete text and selected model before the routed
child task completes.
The saved-model variant remains. Component tests cover equals and short `-m` syntax,
launch policy for both agents, Isaac's config-only Codex arguments, and native
utility-subcommand and remote-attachment exclusion; these are not live coverage.
Those component model-forwarding cases use a supported Codex version independent
of the test runner's installed binaries.
`../test_smart_router.py` checks orchestrator hook activation in fresh Python
processes for both agents; this covers hook startup without live inference.
Its reviewer-outage component cases keep the spawn during unavailable price refreshes
and decline the fallback after root pricing is known; these are not live outage tests.
Component classifiers share native value-option definitions, including multiple
image paths. Component launch coverage includes resume/fork, directory and permission
flags, preserved config/attached-short model pins, and legacy routing flags. The live
native-v2 split-model journey also uses `--no-daemon` and `--add-dir`, validates
effective writable roots, and checks root `smart_router_state` on recorded inference
requests. The empty-tree toggle journey exercises the same launch with feedback
required, retaining native off/on and next-turn attribution. Native `--worktree`
continues through the original native launch, with routing disabled and an explicit
warning. UG live tests do not exercise native worktree preparation or non-Linux
trust/lifecycle behavior.
Component tests also keep forwarded help/version and split/equals remote attachments
unrouted. Model spelling coverage stays in parser/classifier/launcher tests rather
than multiplying the policy matrix or forwarding Claude an unsupported `-m`.

The Claude route-subagent-mod journey checks that the response contains only the
selected model and rationale, the decision pointer, and optionally an explanation
summary, an effort or the router's canonical model name, and matches the decision log. The native mod applies
that model at spawn without rewriting the reviewed tool input. Native task-header
rendering is outside that CLI-contract check.

The unit/component `../test_smart_routing_config.py` checks unset, disabled, enabled, and
conflicting routing, orchestration, runtime, and display flags against the supported presets for both agents. It independently
hardcodes preset values and asserts exact
`resolve_environment` and `apply_config` settings, true-unset omission, unrelated-key and
input preservation, valid-selector consumption, and environment restoration.
Absent/unknown selectors are no-ops; CLI checks cover auth, revert, and launch dispatch.
These component checks do not establish live agent, hook, or gateway behavior.
Three component cases additionally compare the equivalent legacy flags and presets for
`subagent_only_v1`, `subagent_orch_v1`, and `first_prompt_and_subagent_no_orch_v0`;
they verify routing activation, first-prompt behavior, orchestration, and router-name preservation.

Native Windows TUI and hook execution remain outside this integration suite.

The relayed CUJ launches Claude from fresh state through a relayed (subscription-relay)
MPS, with no `ug configure` step, and completes a file task on two models: a bare Anthropic id the subscription serves
directly (`route=relay`) and a Databricks-hosted `system.ai` id the loopback proxy
re-routes to gateway auth (`route=databricks`) — one relayed session reaching both.
It needs a subscription OAuth token (see below). The adjacent mixed-catalog smart-routing
case checks both the relay MPS and GLM in `/model`, then completes a delegated file task.
It opens and dismisses the picker; manually switching the parent model remains uncovered.

The Codex relay check (`test_ug_codex_relayed.py`) uses a fresh home to run
`codex login --with-access-token`, passing the credential on stdin. It then launches
`ug codex --provider <relayed OpenAI MPS>` using the saved token, with `CODEX_ACCESS_TOKEN`
removed from its environment, and asks `gpt-6-luna`
for a short random reply without tools. It requires a completed turn with exactly that answer
and a forwarded `/v1/responses` request that completes with HTTP 200.

Mixed services require a gateway with per-destination credential selection ([gateway change](https://github.com/databricks-eng/universe/pull/3206056)).

The live CI journey covers a direct relay provider. Model-service relay has component coverage;
no live model-service journey is configured in CI.

Component tests in `../test_agent_codex.py` cover native browser sign-in for an explicitly
selected seat service, reuse of a saved ChatGPT login or personal access token, and rejection
of conflicting managed authentication. A signed-out user with a seat service only in the
static model list stays on Databricks authentication. Tests in `../test_cli.py` cover
selecting a relay service outside the saved discovery schema.

This deliberately covers only token login and relay inference. File-tool execution, desktop
configure/revert, desktop inference, managed-file conflict refusal, and browser sign-in are
outside this check. CI runs it in the `codex-relay` job on protected Linux with allowlisted
egress, separately from the full Linux/Windows journeys. Select it locally with
`--codex-version 0.156.0 -- -m 'live and codex and codex_relay'`.

MPS CUJs select preprovisioned services:

- Claude (direct API key): `main.ucode.dont_delete_ci_company_anthropic_mps` in
  `https://dbc-1bb9e8f5-bf3a.staging.cloud.databricks.com`
  (workspace `4168069418041172`). The `anthropic-mps` job runs Claude and the
  `anthropic-mps-copilot` job runs Copilot, each on its own Linux/Windows matrix.
  The workflow defines the URL and
  `ug-ci-sp` client ID as constants; only `UG_ANTHROPIC_MPS_CLIENT_SECRET` is a
  GitHub secret. The runner mints a short-lived OAuth bearer for this workspace.
  The service resolves `databricks-staging-shared-key://anthropic` server-side, exposes only
  `claude-haiku-4-5-20251001` on `anthropic/v1/messages`, and disables all three
  forwarding options. CI never reads the provider key. Claude and Copilot runs are
  both required on Linux and Windows.
  All four lanes use `databricks-protected-runner-group`, with
  `linux-ubuntu-latest` / `windows-server-latest` labels and internal Python/npm
  package proxies. These managed runners can reach staging ingress.
  The job has an explicit fork guard and does not depend on the other workspace's
  bearer validation.
  The configure picker journey also rejects an out-of-allowlist model and verifies
  that its completed file task used the pinned Haiku model. This and Cases 11
  replace the duplicate legacy launches, raw inference, fixture listing, and fresh
  `--version` check, so no separate legacy staging shard or token setup is needed.
  Family-alias resolution remains unit-tested; a standalone live `--model haiku`
  inference and raw Messages response-shape assertions are no longer covered.
  Relay, other-provider, and dedicated CUJ2 fixtures stay in their existing
  workspaces. Missing SP credentials or MPS access fail the new jobs.
  Token-request HTTP failures report the endpoint, status, and up to 2,000 response-body
  characters, with the client secret and encoded Basic credential redacted first.
  `../test_integration_runner.py` covers these diagnostics with controlled HTTP responses;
  these component checks do not establish live authentication or network access.

  For a local direct-Anthropic run, select the dedicated workspace and an explicit
  profile authorized there:

  ```bash
  python3.12 scripts/run_integration.py --claude-version 2.1.323 \
    --workspace https://dbc-1bb9e8f5-bf3a.staging.cloud.databricks.com \
    --profile YOUR_STAGING_CI_PROFILE -- -m 'anthropic_mps and claude'
  ```

  Supply the package-proxy arguments from the local-run instructions below when on
  the Databricks network. Use `--copilot-version 1.0.106` and
  `-m 'anthropic_mps and copilot'` for Copilot. Runs against the original workspaces
  must exclude `anthropic_mps`; these tests require the staging workspace's SP
  access, empty published CodingAgentConfig, and both company-credential SAFE flags.
- Claude (Microsoft Foundry): `main.ucode.ci_foundry_claude_mps` declares
  `claude-haiku-5-5` and `claude-sonnet-5-5` on `anthropic/v1/messages`, plus
  `gpt-5.4` on `openai/v1/responses`. `test_ug_claude_fresh_foundry_mps`
  completes a headless file task from fresh state with an explicit provider and Haiku deployment.
  `test_ug_configure_claude_foundry_mps` selects the service through the real configure picker,
  verifies the saved provider and both family defaults, and completes a Sonnet TUI file task with plain
  `ug claude`. Override these inputs with `--claude-foundry-provider` and
  `--claude-foundry-provider-model` (Haiku), and `--claude-foundry-provider-default-model`
  (Sonnet). Both journeys run in the full Claude lanes on Linux and Windows.
- Claude (custom Foundry): `main.ucode.ci_custom_foundry_claude_mps` declares Haiku/Sonnet 5.5
  on `anthropic/v1/messages`. `test_ug_configure_claude_custom_foundry_mps` selects the service
  in the real configure picker, verifies the saved provider and Sonnet default, then completes
  a TUI file-reading task on Sonnet through plain `ug claude`. Override with
  `--claude-custom-provider` and `--claude-custom-provider-model` (Sonnet).
- Codex (custom Azure OpenAI): `main.ucode.ci_custom_azure_openai_mps` declares GPT deployments
  on `openai/v1/responses`. `test_ug_configure_codex_custom_azure_openai_mps` selects the service
  in the real configure picker, then launches Codex without `--provider` and completes a TUI
  file-reading task on `gpt-6-luna`. Override with `--codex-custom-provider` and
  `--codex-custom-provider-model`.
  Both journeys assert the saved provider, completed-turn model, and normal exit, and run
  in their full agent lanes on Linux and Windows. Codex sets its MPS header at launch;
  the chosen provider persists in UG state. These tests require preprovisioned services and
  never create Azure resources or store upstream credentials.
  Their `custom.direct.header_auth` entries reference UC Secrets
  `main.ucode.ci_foundry_claude_key` and `main.ucode.ci_azure_openai_key`, respectively.
  The suite needs only Databricks authentication and MPS `EXECUTE`; it never reads those secrets.
- Claude (relayed hybrid): `main.ucode.ci_e2e_anthropic_relay_mps`, which also
  requires `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) so the relayed
  launch runs headless instead of opening a browser login.
- Codex (relayed ChatGPT subscription): `main.ucode.ci_e2e_openai_relay_mps` (a relayed
  `{"openai":{"relayed":{}}}` MPS that must exist on the e2e workspace), which also requires
  `CODEX_ACCESS_TOKEN`: a Codex access token (ChatGPT Business/Enterprise admin console) that the
  test passes to native login on stdin and sets in the relay launch environment.
  CI supplies this environment variable from the repository secret `CODEX_OAUTH_TOKEN`.
  Renew the secret before it expires. The ChatGPT workspace IP allowlist must cover both the
  runner's login egress and the gateway's inference egress.
- Copilot (relayed GitHub Copilot seat): `main.ucode.ci_e2e_copilot_seat_relay_mps` (a seat-relay
  MPS that must exist on the e2e workspace), which also requires `COPILOT_SEAT_GITHUB_TOKEN`.
- Codex and Copilot (OpenAI): `main.ucode.ci_openai_mps`, using its allowed `gpt-6-luna` model.
- Antigravity CLI (Gemini Enterprise): `main.ucode.ci-gemini-mps`, using its `gemini-3.8-flash`
  target (`--antigravity-provider`, `--antigravity-provider-models`).
- Codex and Copilot (Azure OpenAI): `main.ucode.ci_azure_openai_mps`, using its `gpt-6-luna` model.
- Codex and Copilot (Microsoft Foundry): `main.ucode.ci_foundry_mps`, using its `gpt-6-luna` model.

Use `--claude-provider` / `--claude-relayed-provider` / `--codex-provider` / `--codex-relayed-provider` to
reproduce another existing service. Use `--claude-provider-model` /
`--codex-provider-model` when it allows a different model. Those choices are recorded in `versions.json`.
No service is created or modified. A missing service, permission, or OAuth token
fails the selected CUJ, rather than skipping it.

The `test_ug_codex_fresh_provider_launch` journey checks provider selection and real agent
CLI launch without inference. Claude's fresh provider discovery journey covers its
launch, model picker, and selected-provider routing header in generated settings.
The configure, Foundry, and custom MPS journeys additionally
require inference and file-reading task completion. Codex discovery journeys also
check its app-server model catalog.

The tracing journeys are part of their respective Full agent lanes and use the existing
e2e workspace and bearer. Because that workspace deliberately has no published managed
configuration, each journey injects only a tracing-enabled CodingAgentConfig input (the
`claude_tracing.json` / `codex_tracing.json` / `copilot_tracing.json` fixtures) through the suite's managed-config stub; the agents, inference, OTLP export, and table
verification remain real. Each adds the prompt's UUID as a trace-safe
`ug_integration_marker` attribute, resolves the destination table from the workspace tracing
configuration, waits 30 seconds, and queries that table through an existing SQL warehouse.
The tests assert that a span with the marker arrived and identifies the requested model.

Scoped discovery additionally requires Model Services
`main.ucode.ci_e2e_claude` and `main.ucode.ci_e2e_codex`. Override them with
`--parent-schema`, `--claude-parent-model`, or `--codex-parent-model`. The tests
consume but never create or modify them. Claude and Codex scoped pickers must
match the parent schema's live gateway catalog, which must include the configured parent model.

These unmanaged journeys require a workspace that publishes no CodingAgentConfig.
Before any of them configures or launches an agent, a session-scoped, read-only
List request checks that prerequisite. A published config fails with its resource
name; the suite does not delete it, inject a null config, or bypass admin policy.
A code/collection pass does not establish that the live workspace meets this
prerequisite; the live check must pass on each run.

See [Claude gateway catalog component coverage](../README.md#claude-gateway-catalog-coverage)
for loopback, fallback, and relay persistence checks. These do not establish a live gateway or
native agent pass.
The component checks also verify header precedence on the wire and a live refresh when ambient
headers change while the loopback server returns the captured catalog.

Current main enables discovery automatically; it has no `UG_ENABLE_MODEL_DISCOVERY`
switch or configure-time `--model-location`. Cases 7/9 cover configured/fresh
Claude default discovery, including its real gateway cache and picker. Claude's
recognized `anthropic-aigw-<8-hex-digits>-` aliases are unwrapped for `system.ai`
membership and discovered-family checks; malformed aliases, non-system models,
and duplicate raw IDs still fail. Cases 8/10 require ug's discovered `system.ai`
models while leaving Codex's model and reasoning preferences unset, and expose
Codex's native catalog without a scoped file.
Cases 11–14 retain the exact provider/parent catalog assertions for supported launch
overrides. Configured/fresh provider launches (case 11) and managed discovery launches (case 01)
retain cache state and the last 16,000 redacted characters of Claude's native startup debug log
when boot or picker assertions fail. Missing/unreadable debug logs are recorded without replacing
the original assertion. Offline component checks cover capture, truncation and credential
redaction; they do not establish a live reproduction of a startup-fetch failure.
Cases 11/13 also require explicit Claude provider/model-location launches to replace
built-in picker rows when no managed config exists. They also check that the remaining
Default row names the model in the scoped fixture catalog, selected through the launch-only
`ANTHROPIC_DEFAULT_MODEL` environment variable. Unit tests cover the existing Opus, Sonnet,
then Haiku preference for catalogs with multiple families. Plain Claude launches replace the
picker with the gateway catalog (saved family defaults first) but keep Claude's own starting model.
Repeated UG-owned picker refresh and preservation of unrecorded or edited admin pickers
have component coverage in `../test_managed_model_lifecycle.py` and `../test_agent_claude.py`;
these discovery journeys do not validate repeated live `/model` launches.
Obsolete disable-flag scenarios and duplicate managed variants are
removed, not skipped; managed discovery and rejection remain covered by Cases
1–6. Repository scenario numbers run consecutively from 01 to 14, with
configured/fresh variants sharing a number. External design-document numbering
remains unchanged and is independent of these repository IDs.

The parent-schema catalog is API-specific: Claude's cache must contain exactly
the Claude service. Codex's app-server catalog must exactly match a separate read-only
Codex model-list request with the parent-schema header, including the dedicated Codex
service and no out-of-schema models. A Claude service is included only if that API
advertises it as compatible. Extra, missing, or duplicate app-server entries fail.
Codex provider discovery also compares the full app-server list with an independent
provider-scoped model-list request and requires `--codex-provider-model` in that catalog.
Claude provider discovery still requires the exact `--claude-provider-model` ID
in its cache. For the default `claude-haiku-4-5-20251001` fixture, Claude can
deduplicate it into the native Haiku picker row (Haiku 4.5), while an explicit
provider or parent replacement picker can render the raw gateway ID/display name;
the assertion accepts either numbered-row form. Custom Model Services must
still appear by their gateway IDs or display names in a numbered picker row;
startup banners and footer text cannot satisfy discovery assertions. Cases 7–14 send no inference prompts;
they only configure, list models, and open/close the picker. The two dedicated CUJ7 fresh-state
cases instead complete real file tasks through `--workspace` and `--model-location`, using
`ug_e2e.models.claude_haiku` and `ug_e2e.models.gpt_luna`. The two fresh `--provider`
journeys check setup and launch with existing services, without inference.

There are **89 live cases** (including 12 marked TUI journeys) and **8 installation
checks** with Claude and Codex; selecting OpenCode adds two live headless cases and two `managed_fixture` cases; selecting Copilot adds eighteen live cases; selecting Antigravity adds ten live cases (one TUI); selecting VS Code adds four live cases (three drive its window). One
**`workspace_switch` case** uses two real workspaces and checks skills MCP cleanup and a completed
Claude task. A further **44 `managed_fixture` cases** (twelve of them also `live`) run on the
managed workspace with a checked-in JSON CodingAgentConfig from `tests/fixtures/managed_config/`
injected through `UCODE_MANAGED_CONFIG_STUB`; there are no cases that read a published config.
Twelve explicit configured/fresh Claude and Codex discovery and source-override journeys use the
`claude_mps.json` / `codex_mps.json` fixtures, which set each agent's source to its dedicated MPS.
The other cases cover focused model, MCP, skills, saved-config replay, foreign-workspace refusal, and lifecycle shapes, including
per-agent model reconciliation and managed skill cleanup. Of the two Claude default-model cases,
the MPS case stubs a `main.ucode.dont_delete_ci_company_anthropic_mps` source and the `system.ai` parent-schema
case stubs a Unity Catalog source; both verify the generated settings
files retain all admin-authored family defaults. Their replacement pickers contain those mapped defaults plus
the independently fetched MPS or UC schema catalog. MPS family shortcut rows remain separate
from catalog rows for the same target; UC model IDs are deduplicated and catalog labels are retained.
Direct renderer tests cover default/catalog composition, while focused CLI regressions verify UC
catalog discovery with overall defaults, family defaults, or both, along with explicit model
selection and preservation of static model lists. The MPS case runs in the staging `anthropic_mps` lane. The UC parent-schema case
continues to use the managed workspace and its existing bearer.
Across integration and dedicated CUJ7, the 14 numbered scenarios comprise 24 journeys:
12 managed and 12 unmanaged. Integration contains 22 of them (12 managed, 10 unmanaged);
configured unmanaged cases 7 and 8 run in `e2e_cuj/test_cuj7_model_discovery.py`.
The complete integration suite collects 131 executions (128 with Claude and Codex selected).
See the named coverage and gaps matrix in
[../README.md](../README.md).
The Claude debug-file launch marker is component-tested; this suite has no live marker journey.

`test_ug_codex_initial_prompt.py` adds real-workspace journeys for Isaac config/flags,
`--no-daemon`, initial/follow-up policy input, feedback-required off and attached/config/profile
model pins. The existing HTTP recorder asserts actual `x-codex-turn-metadata`, current
`latest_user_instruction`, live selections and startup validation responses. These tests
also cover bare attached/config model launches, require zero selections while routing is
off, and inspect policy input under the request's native `route_selector.config` schema.
Run these through the approved CI workspace journey.

The native v2 assignment journey requires Codex 0.171.0 or newer. It uses a bundled
v2 catalog and a user-owned observer hook, without test-supplied native feature flags.
It selects the orchestration-enabled `subagent_orch_v0` preset. The requested multiline
assignment must begin the PreToolUse message, optionally enclosed by BEGIN and END lines;
an orchestration contract may follow. The test matches the full native message at the router
and recipient, and matches the router decision's
SHA-256 digest and character count to that message.
The observer retains the caller's task name; the child path includes `__sr_on` for attribution.
The launch/off/on journeys match audit digests against native assignment text;
CUJ4 matches them against the recorded real router requests. The native journey also requires
successful file-tool output and child completion in the routed-model turn, plus a completed parent
turn on its selected model; it does not depend on either model copying the file value verbatim.
Full native plaintext and preserved settings remain required. Select it with
`--codex-version 0.171.0 -- -k test_ug_codex_native_v2_plain_assignment_routing`.
Its `exec-stdin` variant exits after native TUI hook approval, then completes the
same delegated file task through piped headless JSONL execution and checks
served inference metadata without bypassing hook trust.
Routed exec resume/fork, headless opt-out and signals remain automated live gaps.
The `codex_smart_routing` marker also selects the native launch/off/on journeys,
managed routing banner, catalog-fallback routing-on case, and the routing-on
`ug codex app-server` help and client cases. The baseline lane keeps one routing-on
app-server client case, which checks that Codex below 0.171.0 runs the app-server
without smart routing and without an upgrade prompt. To reproduce the
baseline lane, use `--codex-version 0.156.0 -- -m 'live and not codex_smart_routing'`.

```bash
# Append one of these selections to the runner command:
-- -m live         # default: all live user journeys
-- -m smoke        # six Hosted, custom OAuth CLI TUI, and headless journeys
-- -m 'live and tui'  # twelve interactive live configuration/model-discovery journeys
-- -m 'live and claude' -k trace  # installed Claude -> gateway -> configured trace table
-- -m 'live and codex' -k trace  # installed Codex -> gateway -> configured trace table
-- -k test_ug_codex_app_server_client_initializes  # one named journey and its variants
# Use --installation-only before -- for package checks without credentials.
```

The old focused checks are now descriptive CUJs with setup and outcomes visible
in each test. Duplicate boot-only checks are incorporated into the Databricks
configuration TUI journeys. Real failures, including generated
config left after revert and banners on app-server stdout, remain assertions.
Live MCP/skills functionality, the broad configure-option matrix, and other
agents are outside this focused revision.
Custom OAuth search dispatch and refresh are covered by component tests in
`../test_mcp_web_search.py`; no live search request, delegated search, or classifier
permission decision is asserted by those tests or this integration suite.
`../test_agent_claude.py::TestRegisterWebSearchMcp` checks absent-entry removal
skipping, stale generated-entry replacement, and registration after removal errors
with replaced Claude MCP helpers; these are component checks, not live CLI evidence.
`../test_mcp_web_search_concurrency.py` separately covers stdio search concurrency,
the four-worker limit, cancellation, worker errors, EOF draining, and interrupted
input cleanup with controlled auth/HTTP boundaries. It does not establish live
gateway concurrency or latency.
External-provider ownership has local configuration/subprocess coverage in
`../test_claude_search_provider.py`. Live Isaac provider discovery and search,
including both parent and child catalogs, remain separate acceptance work.

The workspace-switch CUJ is an exception to that deferred multi-workspace scope:
it configures the first workspace and registers its skills MCP through `ug skills`,
switches to a second real host using that host's bearer, and verifies the stale
registration is removed from Claude and the target workspace state. It preserves
the first workspace's saved bucket, repeats configure, and requires a completed
Claude file task on the second workspace. This exercises real commands, state,
and agents without injected configuration. Deterministic duplicate-attempt and
timeout/missing-executable regressions remain in `../test_mcp.py` and `../test_cli.py`;
the CUJ does not force an agent failure.
The switch reports one removal from previously configured workspaces; the old
"Dropping stale entry" warning applied when the target inherited the source's MCP selection.

Run this case with both agents installed if either workspace's managed config
enables both. Supply the second workspace and its bearer explicitly:

```bash
# DATABRICKS_SECOND_BEARER must already contain a token for SECOND_WORKSPACE_URL.
python3.12 scripts/run_integration.py \
  --ug-version checkout --claude-version 2.1.323 --codex-version 0.156.0 \
  --workspace FIRST_WORKSPACE_URL --profile FIRST_WORKSPACE_PROFILE \
  --second-workspace SECOND_WORKSPACE_URL -- -m workspace_switch
```

`UCODE_TEST_SECOND_WORKSPACE` is the environment equivalent of `--second-workspace`.
Missing credentials or equal workspace hosts fail the selected test. The runner
records both URLs in `versions.json`, redacts both bearers in evidence, and passes
only the active workspace's bearer to each tested command. CI runs the case in
the existing **Managed config · Claude** lane: the first host uses
`E2E_ADMIN_WORKSPACE` and its service-principal credentials; the second uses the
existing `UCODE_TEST_WORKSPACE` / `DATABRICKS_BEARER` secrets. That lane is
required for full/live runs. Collection or lint success is not a live pass.

The configure terminal helper recognizes `[✓]` / `[ ]` agent checkboxes as well
as legacy markers in older pinned ug releases. It explicitly toggles
the requested agent on and all others off before submitting; the existing live
journeys still require a completed agent task.

## Reproduce a failure

Each run writes a new `.integration-runs/<timestamp>/` directory containing:

- `versions.json`: requested and observed ug/agent versions, Python, Node, uv,
  Databricks CLI, platform, source revision/diff, suite hash, and wheel hash when available.
- `dependencies.txt` and `npm-lock.json`: the resolved Python and npm dependency
  graphs. Replay them with `--constraints` and `--npm-lock`.
- `test-dependencies.txt`: the separately installed pytest, recorder (`httpx`), and
  terminal-tool dependencies.
- `junit.xml`: exact test outcomes and parametrized case names.
- `artifacts/`: command arguments, exit codes, timeout status, redacted output,
  app-server protocol diagnostics, and TUI transcripts/rendered screens plus
  keystroke actions and routing logs. No credential files are archived.
  Claude subagent launch/off/back-on journeys also write `claude-response-protocol.json`
  on success and failure, after the recorder's existing bounded drain. It includes the
  metadata for the full inference history, including pending responses, with request sequence,
  HTTP status, parse state, and allowlisted content block types and stop reasons.
  It excludes request and response text and tool names or arguments. A `tool_use` block does not
  identify a named tool or establish which service caused a protocol failure.
  It reports recorder status, including the existing synthetic 502 for interrupted upstreams,
  and cannot diagnose truncated protocol bodies because their partial structure is discarded.
- `wheels/`: the tested wheel when built from the checkout; replay it with
  `--ug-wheel`. For release installations, `installed.txt` records the resolution.

Teardown invokes real `ug revert` through a PTY when setup created state, restoring machine-level
configuration through the public CLI. Per-test homes and working directories are
then deleted even on failure.
The working directory is outside the checkout so an agent cannot inherit its
project settings or instruction files by walking parent directories. Virtualenvs,
agent packages, and build caches remain under the results directory for local
inspection; remove that run directory when finished. Agent versions are checked
before and after the suite so an automatic upgrade cannot silently change the
combination being tested. Model requests and subprocesses have deadlines, and
the process group is cleaned up after each command.
CI passes `UG_INTEGRATION_NPM_CACHE` only to test execution; isolated native sessions map
it to `NPM_CONFIG_CACHE`. Agent installers keep their ordinary npm cache, and the internal
hint, npm auth and user-config settings are not forwarded to native agents.
Cache preparation is optional; native dependency checks and all tests remain mandatory.
The OpenCode setup action primes `@opencode-ai/plugin` at the exact CLI version and keys
`_cacache` by version, OS and architecture. PRs restore only; trusted scheduled main runs save it
after native execution, before budget checks, so a budget failure cannot prevent the first
trusted scheduled main run from populating that version key.
Native config, auth, project files and all other npm settings remain isolated; no model or
routing check is replaced by this dependency preparation.
Selection after `--` accepts `-k`, `-m`, `-x`, and `--maxfail`; configuration and
report paths cannot be overridden. `--installation-only` always restricts the
selection to installation checks, including when additional filters are used.
`--headless-only` restricts it to the two named prompt-argument journeys (one per
selected agent). The two modes are mutually exclusive.

## Run in GitHub Actions

Manual **Integration** dispatch defaults to every lane. Select
`desktop_routing_platform=macos` or `windows` to run only that platform's existing
Codex Desktop routing job; the run name identifies the subset. Pull-request and reusable
workflow runs retain complete coverage, including callers that supply no selection.
Use `desktop_routing_workspace=eng-ml-inference-staging` only with a platform selection
to target that workspace with the existing CI service-principal credentials. The runner
must authenticate there; this option does not grant access or replace shared secrets.
The two routing jobs use the approved JFrog `db-pypi` and `db-npm` proxies with GitHub
OIDC. Only these jobs have `id-token: write`; reusable callers forward the permission
ceiling without granting it to other jobs. Their short-lived credentials are passed only
to package installation subprocesses, redacted from diagnostics, and removed before
native tests. `scripts/run_integration.py --package-auth jfrog-oidc` requires the two
approved JFrog registry URLs plus `UG_INTEGRATION_PACKAGE_USERNAME` and
`UG_INTEGRATION_PACKAGE_TOKEN`. Other runs ignore these ambient credentials.
Platform selection preserves pinned app
versions, native UI assertions, artifact uploads and required PR coverage. Contract tests
verify selection and event coverage; they do not prove a native UI pass.
The macOS command journey discovers its executable native Codex CLI inside the pinned
bundle's Resources tree and records the bundle-relative path. Missing or ambiguous
runtime candidates fail; the installed standalone CLI cannot substitute. Version and
native capability probes still run before the integrated GUI launch.
The prepared Windows command journey scans only the actual installed MSIX root,
and requires exactly one native `codex.exe` PE executable. Traversal is iterative;
each file and directory consumes the unchanged 20,000-entry budget, so depth is
bounded by that budget rather than a separate shallow cutoff. No deeper subtree is
silently skipped. Linked candidates, incomplete or over-budget scans, missing or
ambiguous runtimes fail. It records
the package-relative selection and invokes that exact binary for its version probe;
an installed standalone CLI cannot substitute. Its public launcher receives only
supported `--native-cli`/`--app` arguments. Unlike direct Windows launches, this path
does not append `--force-renderer-accessibility` through the public CLI. UIA must
observe the actual GUI without that extra argument or fail. GUI discovery requires
one visible process with the exact installed image inside the launcher's Windows
job, and adapter readiness uses validated session records from that same job.
These local filesystem/component checks do not establish Windows GUI acceptance.
Run 52811048883 stopped at the old 12-level discovery assertion before the CLI
probe. Only that fixed assertion is established; the actual package path/depth was
not exported. A synthetic nested dependency tree reproduces the same assertion,
and now passes while deep candidates still participate in ambiguity detection.
Native runtime compatibility, launcher handoff and UIA remain unverified by this fix.
Run 52814260584 then reached two eligible native candidates and stopped at the
unchanged exact-one assertion before the CLI probe. No complete candidate paths
or pinned Windows selector were established from that run. Before discovery, the
Windows journey now records `bundled-executable-selection.json` from the installed
package's `app/resources`: bounded public compiled-code references to CLI/app-server
override names, without reading runtime environment values or user config.
The shared reader preserves macOS's `Contents/Resources` default, at most 16 sources
and 16 references per source, existing context bounds and 256 MiB scan limit per source.
After a complete scan and before the guard, `bundled-codex-candidates.json` records
entry/candidate counts plus at most 16 complete eligible package-relative paths of
4096 characters each. Omitted paths set an explicit truncation flag and still count
as candidates. No raw machine paths, argv or whole archives are exported. This is
observation only: it neither picks a candidate nor deduplicates binaries, and two
eligible candidates still fail generic discovery. The later explicit resource-origin
mode below uses independently verified pinned source without changing that default.
Run 52817767184 retained two complete candidates (`app/Codex.exe` and
`app/resources/codex.exe`) but its public contexts omitted the shared helper definitions
and build flag mapping. The Windows observer now adds semantic anchors
`CODEX_WINDOWS_REGISTERED_CORE` and `codexWindowsAppContainedCore`, with up to 16 KiB
before and after each match. Existing CLI/runtime references are collected first;
semantic references share the same 16-per-source cap and flag omissions explicitly.
Source scan/count limits and the macOS default remain unchanged. Captured contexts
remain unresolved evidence; the collector does not infer helper bindings or a selector.
`public_build_flag` stays unresolved with `getter_mapping_not_established`, since the
collector does not parse/project embedded package JSON for that flag. The resource-origin
choice below does not depend on its value or actual runtime branch. No whole JSON is
exported for that flag. `application_manifest` optionally projects only declared,
validated Windows-relative `Application` executable literals from `AppxManifest.xml`.
That file must be regular and contained, at most 256 KiB, with at most 16 applications
and 4096 characters per executable. Unsafe paths, XML entities/DTDs, unreadable or
invalid files produce fixed unresolved reasons without raw XML or exception text.
Declarations are public metadata and do not select binaries or prove GUI/CLI compatibility.
Run 52823820345 exposed pinned public import bindings: module 7103 uses `f=r(29805)`,
and the startup flag getter uses `P=n(8892)`. Their definitions were still outside
captured context. The Windows observer now targets only the matching numeric factory
headers for modules 29805 and 8892 in the observed compiled layout. Ordinary imports,
calls, other IDs and invalid factory argument lists do not qualify. Each observation
starts at the signature and retains at most 32 KiB after it, without expanding to dump
an entire module. CLI/runtime references retain first priority; pinned definitions
precede broader semantic context under the same combined 16-reference/source budget.
Source/scan caps and existing Mac/semantic windows remain unchanged. `module_capture`
reports requested/observed/captured/uncaptured IDs, omissions, truncation and unresolved
status. The public flag literal `"1"` alone does not establish the getter mapping or
selected branch. These source observations do not themselves select a binary.
Run 52827073943 captured module 29805 at offset 14217675: `WD` exports `P`, which
passes the Windows `codex.exe` name and `resourcesPath` to `v`; its bundled source
is `join(resourcesPath, executableName)`. Runtime may register/copy/relocate that
source, so a runtime destination is not inferred. The command journey now supplies
the actual installed package's `app/resources` to `windows_bundled_codex` and requires
exactly one PE-qualified canonical `codex.exe` there. It still scans the complete
package under the unchanged 20,000-entry budget and records both native candidates.
The role of `app/Codex.exe` remains unclassified. Missing/invalid origins, external
or linked resources/native files, and canonical case aliases fail without fallback.
Generic discovery's exact-one default, PE/root/link/error guards and every journey
assertion remain unchanged. `bundled-codex-runtime.json` labels this choice
`pinned_resources_origin`. Local fixtures reproduce the original ambiguity and
verify opt-in selection/refusal; actual native CLI and GUI acceptance remain pending.
Run 52830571337 progressed to GUI discovery, then failed with WinError 5 during
an image query. The denied process and its visibility were not captured. Source
queried every owned job member before window enumeration; a controlled nonvisible
query-denied child reproduces that separate defect without proving the live node.
The waiter now enumerates job membership and visible window owners first and queries
only visible owned candidates. Every such query must succeed or return the existing
known-exited signal; indeterminate/access-denied images still fail. Exact installed
image selection, uniqueness, launch/job cleanup and all journey assertions remain intact.
`chatgpt-commands-gui-discovery.json` records one bounded flat snapshot on return/error:
attempt/inventory/query counts, snapshot-availability booleans, fixed stage/error labels,
numeric WinError and failed-query owned/visible booleans. Counts cap at 65535 (owned,
visible-owned and found-image counts at 256), with an explicit truncation flag; WinError
is a bounded signed/unsigned 32-bit integer when present. It contains no process IDs,
paths, image values, argv, environment, payloads or exception text. Each attempt resets
current inventory availability; stale counts cannot imply a current snapshot. Diagnostic
storage failure does not replace the original discovery error. Startup GUI metadata
also uses booleans instead of persisted process IDs. Native verification remains pending.
Run 52834521530 then selected the GUI successfully but retained zero setup/restart
events and never reached first interaction. This does not distinguish missing stdout
transport from an unready runtime.
`tests/test_launcher.py` adds an independent standalone parent → real launcher →
standard Python child contract: console on Linux, console plus installed `pythonw.exe`
on Windows. It requires fixed binary input/EOF, exact separate/merged output and 0/7
status; a direct explicit-pipe runtime control checks fixture capability independently.
Bounded owned-process cleanup and closed-standard-descriptor cases protect
no-I/O launch behavior. Missing Windows GUI runtime is a failed prerequisite, not a
substitute or skip. New cases disable functional reruns and retain only synthetic
counts/hashes/status, not raw child output. Run 52842044610 then demonstrated all four
Windows GUI handoff failures, with passing direct runtime, console handoff and
all-closed controls. The scoped Windows launcher repair explicitly forwards valid
raw standard descriptors with restricted inheritance, uses `DEVNULL` for absent
members of a mixed set, and preserves omitted stdio when all are absent. Mixed
descriptor cases preserve the surviving channels and status; other descriptor-query
errors propagate. Actual Windows after-results remain required. Desktop's strict
setupStart/start_process/connected/model-list gate stays unchanged; neither its
failure cause nor Desktop/model/usage acceptance follows from these launcher tests.
Read-only handoff diagnostics retain executable-selection references from the installed
bundle and descendant process argument shape. They exclude argument values and
environment, and do not substitute for correlated native command receipts.
Snapshots run before baseline and after baseline success or failure. Static
runtime-override context stays bounded to the installed app's plaintext code.
Before normal setup, both command journeys also record a separate
`bundled-plugin-lifecycle.json` from packaged public resources. It captures exact
quoted `plugin/install` and `plugin/installed` source literals with byte offsets
and bounded context: at most 16 sources, 16 references per source (eight reserved
per literal), a shared 256 MiB scan budget and 16 KiB on either side of a literal.
Omission, truncation and unavailable sources stay explicit. This observation
always reports unresolved definitions; transport references alone establish no
visible setup step or global readiness barrier. It changes no UI action, setup
gate, baseline, command, settings comparison or acceptance requirement. Local
file tests validate capture boundaries, not pinned native UI readiness.
The plugin report also targets only public compiled factory headers
`P27Z(e,t,n){` and `fGFs(e,t,n){`, grounded in the captured onboarding and
announcement imports. These observations reuse the same mapped bytes and shared
scan budget, with at most 32 KiB following the short ASCII header. Existing RPC
references and contexts keep priority and remain unchanged; module observations
use at most one remaining slot per module under the same combined 16-observation
limit per source. Duplicate definitions are counted and left uncaptured within a
source; cross-source duplicates are also explicit. Absent-in-scan, incomplete,
budget-omitted and context-truncated states never imply a resolved definition,
visible setup completion or readiness. No journey call or action changes.
The `fGFs` factory was subsequently observed to hold announcement state; it does
not itself schedule installs or provide a completion barrier. A further additive
observation targets only decimal or quoted object-property-shaped `525659` keys.
A unique candidate may use one slot left after existing RPC/module captures under
the same combined 16-per-source limit; duplicates or no budget retain no context.
It remains lexically unverified and mapping-unresolved, with no filename selection
or loader execution. ASAR entry addressing uses only the canonical subset of the
immutable official [archive format](https://github.com/electron/asar/blob/41df55fdda06f4b9241e5486b9ebbea173908c2f/src/disk.ts#L324-L447)
and [Pickle implementation](https://github.com/electron/asar/blob/41df55fdda06f4b9241e5486b9ebbea173908c2f/src/pickle.ts#L120-L229).
Serialized-header input is limited to 8 MiB, its JSON to 262,144 values/frontier and depth 64, and member paths
to 4,096 UTF-8 bytes. Strict types, duplicate-key/path/range/overlap checks precede
new candidate scanning. Only packed `.js` ranges containing a complete previously
captured public context qualify; links, unpacked entries and other payloads are
excluded. The one excerpt is clipped to its member and the existing prefix, with
at most 16 KiB on each side of the key. Only its validated relative entry identity
and numeric range may be projected. No extra open/map, outside-prefix read,
archive extraction or `P27Z` payload capture is added. Unknown coverage and
unsupported actual archives stay explicit. This is preparation for source review,
not a native readiness/settings repair or a baseline change.
When the header cap refuses, separate `asar_preflight` metadata now preserves the
**declared** UInt32 size instead of losing it. Its eight fields contain only the
declaration/current limit/mapped byte count, raw file/prefix fit flags and three
validation/parse flags. Raw fits do not establish canonical validity. Flags turn
true only after the existing size-Pickle and full canonical checks; JSON-attempt
is set immediately before the real parse after strict UTF-8 decoding succeeds.
Unopened and not-applicable cases stay null. Run 52886328874 measured declarations
of 5,366,112 bytes on Mac and 5,336,664 on Windows. The explicit reviewed policy is
8,388,608 bytes of header input, an eightfold increase from the earlier 1 MiB cap;
these declarations do not establish actual canonical/index validity. All other
limits and validation ordering remain. This input bound is not a hard heap/RSS
bound: full JSON allocation occurs before node/depth validation.
Separate `asar_validation` metadata reports only fixed stages/checks/kinds and
bounded numeric progress at existing checks. Visited nodes and a frontier lower
bound are not totals unless the census completes; a depth failure leaves the
uninspected current-child frontier null. Entries seen and unexpected-field counts
never include names or values. Unperformed work stays null and a failed guard
stops normal admission immediately. Newly admitted headers may honestly fail node,
depth, schema or range validation; no limit grows automatically.
A reviewed separate `asar_diagnostic_census` permits additional numeric work only
after the original `node_limit` refusal. It restarts at zero from the existing
decoded root, with at most 8,388,608 extra logical-node visits shared across all
sources. Each pass is also bounded by the validated JSON string byte length.
Lazy built-in iterators use O(depth) extra state; depth 65 or work exhaustion
leaves completion false and total null. Known remaining-child counts establish
exact-budget completion without an extra iterator advance. The fixed/numeric
metadata reports pass allowance, actual visits, stop reason, completion, total
only if complete and maximum depth seen; other sources retain null. A root
budget summary records the global allowance and actual visits, including partial
passes. The original admission refusal, partial validation fields and null/zero
loader results for a refused tree remain unchanged even when the diagnostic completes. It never
retries indexing, validates entries or scans candidate payloads. No reparse, extra
open/mapping, member/payload or outside-prefix read is added. The existing decoded
tree is held longer; this is no hard heap/RSS or wall-time guarantee. Native/UI/
baseline assertions remain unchanged. Run 52896307475 independently completed a
fresh public-header census: Windows 178,845 values/depth 31 and Mac 179,958/depth 41.
The reviewed normal JSON-value/frontier cap is fixed at 262,144 instead of 20,000,
an explicit 13.1072-fold increase with 82,186 values of headroom above the measured
maximum. JSON values include containers and scalars; dictionary key strings are
not separate nodes. This is neither an archive-entry count nor a heap/RSS bound.
A finite tree's seen+pending+immediate-children frontier is a lower bound on its
full node count. The larger fixed allowance permits these counts to reach all
existing root/entry/schema/path/offset/range/overlap checks in their original order;
it does not prove those checks will pass. No prior diagnostic result grants
admission. The separate diagnostic still runs only after the current node cap
refuses. Newly admitted inputs may intentionally change normal census, index and
loader results and leave diagnostic census null. Depth 64, 8 MiB header input,
4,096-byte paths, shared 256 MiB source scan, 16 sources/combined observations,
20,000 discovery entries and the global diagnostic visit budget remain unchanged.
No adaptive growth, additional I/O, filename selection or native-flow change is
added. Synthetic archives at both measured counts and below/at/above the new
boundary verify policy behavior and remaining strict refusals. Actual pinned index
validity, loader binding, visible setup completion and settings acceptance remain
unproved.
When the existing index validator first rejects overlapping packed ranges,
`source.asar_overlap_diagnostic` adds exactly four endpoint integers plus one
fixed relation (`same_range`, `current_contained`, `previous_contained` or
`crossing_overlap`). Coordinates are absolute offsets from the beginning of the
archive, with half-open ranges, computed by the existing 8+header-size+offset rule.
Tracking only the previous accepted nonempty range uses O(1) additional state.
The original sorted comparison and first genuine `entry_overlap` raise remain;
only exact repeated nonempty ranges are accepted under the official format contract
below. No later pair is examined after an actual refusal. Empty ranges never replace the
tracked nonempty range, and touching endpoints retain their prior acceptance.
Unopened/non-ASAR/earlier-refusal/no-overlap cases keep the diagnostic null. No
name, path, file type, content or extra code context is recorded; no parse, scan
or I/O is added. All old report fields, limits, loader null/zero refusal results,
UI flow, baseline, first commands and native acceptance assertions are unchanged.
A relation is evidence about the first refused declared ranges only; it does not
establish intentional sharing, a malformed-archive cause, loader mapping or readiness.
Official immutable [Filesystem.storeFileEntry](https://github.com/electron/asar/blob/41df55fdda06f4b9241e5486b9ebbea173908c2f/src/filesystem.ts#L215-L244)
documents identical-content storage reuse; the [API](https://github.com/electron/asar/blob/41df55fdda06f4b9241e5486b9ebbea173908c2f/src/asar.ts#L282-L297)
propagates the duplicate flag and both [disk writers](https://github.com/electron/asar/blob/41df55fdda06f4b9241e5486b9ebbea173908c2f/src/disk.ts#L225-L230)
omit duplicate payload writes. Exact equality of both endpoints is therefore
accepted by the observer's overlap loop, with every alias entry retained. All
other overlap and earlier schema/path/offset/range checks keep their original
order. The diagnostic remains null for supported exact sharing and records the
first actual containment/crossing refusal, including one after an alias group.
This is a format contract, not proof of the observed producer's intent.
To bound repeated loader matching, a set checks eligible JavaScript `(start,end)`
keys before any loader regex scan. Repetition returns local unresolved reason
`ambiguous_entry_range`: scan_performed=false, candidate_count=null, captured0,
no excerpt and coverage_complete=false. No alias record/path is selected, removed
or coalesced, and candidate counts are not invented or clamped. Space is bounded
by the existing eligible list/node budget. Only eligible JavaScript ranges take
part, so a sole eligible JS entry sharing bytes with a non-JS entry remains eligible.
The existing matcher and priorities are unchanged for unique eligible ranges.
The earlier overlap check makes distinct accepted windows disjoint; this new
guard prevents repeated matching of any eligible shared physical window.
The new reason stays local: when no source scans, the unchanged root aggregation
reports `not_scanned`; any other scanned sources contribute only their existing
observations, with incomplete overall coverage. All format/source/context limits,
I/O, normal UI flow, single baseline, first sends and acceptance assertions stay
unchanged. Local synthetic before/after tests establish this observer correction,
not actual pinned index validity, loader mapping or native settings acceptance.
The report also adds an always-unresolved public entry-prefix observation. Its
only selector is the exact known quote-constrained
`n.e(525659).then(n.bind(n, same-quoted P27Z))` text inside ORIGINAL exported RPC
byte windows of the same map. It does not search modules, other source regions
or another member. Absolute byte offsets deduplicate overlapping contexts, even
when decoding a context began mid-UTF8. A unique observed anchor must associate
with one logical validated packed JS entry enclosing a complete supporting
context; duplicate aliases and incomplete/unvalidated associations yield no prefix.
The optional prefix starts at that entry's absolute offset, clipped to entry/map
and32KiB, and follows all old RPC/module/loader priorities under the combined16
observations/source limit. At most one provisional prefix window is read globally;
later source ambiguity discards only its additive observation and never reads a
later candidate prefix. Global identity is source+byte offset, not offset alone.
A strict UTF-8 decode failure records fixed metadata and no excerpt without a retry.
New source `entry_prefix_observations`/`entry_prefix_capture` fields and root summary
record scoped counts, support indices, validated relative entry/range, prefix
limits and ambiguity/omission/truncation states. `support_windows_complete` is
limited to exported RPC windows; `coverage_complete` stays false. Every observation
remains unresolved with definitions/mapping/lexical/loader-binding flags false.
It may provide public code for later review; it automatically identifies no
bootstrap, renderer, async chunk, runtime or filename rule. The old zero loader
result is not replaced by a fallback. All original report fields, native flows,
baseline, first commands, strict settings assertions and deadlines remain exact.
Already validated private entries are handed to the observation in the same pass;
no ASAR reparse, extra open/map/member/outside-prefix access or cap increase occurs.
Synthetic fixtures verify these boundaries. Approved bounded source review later
verified an ESM module-table prefix already present in an exported RPC window;
entry identity and any visible setup criterion remain unestablished.
If the unchanged full-support-context predicate finds zero entries, an additive
`source.entry_prefix_anchor_relation` records a numeric diagnosis only. It reuses
the existing unique34-byte anchor, original support bounds and validated JS
entry list. Full-anchor containment and positive intersection are separate logical
counts; empty entries are excluded from intersections. If exactly one full-anchor
JS container exists, its absolute start/end and up to16 support-window before/after
overhang rows are projected. With zero or multiple containers, bounds and rows
stay null. No filename/kind/path/content is exposed, aliases are not coalesced
and no entry is selected for capture. One extra O(entries+supports) numeric pass
after this failure is authorized; it retains O(1)counts/one entry reference plus
<=16 rows. There is no parse, literal/context/prefix search, new mapping/I/O or
resource-cap change. The old failure count/reason/return, zero prefix reads and
all previous report fields stay exact; every other state has a null relation.
Even a unique anchor container with measured overhang does not relax the original
whole-context guard or establish runtime binding/readiness. This increment adds
no new prefix capture, baseline action, first send or settings assertion change.

An additive public runtime-symbol candidate stage now searches the exact
ASCII-identifier-bounded `__rspack_esm_ids` symbol in all already validated packed
JavaScript ranges inside the existing map. This is a separate, explicitly broader
search scope; old loader eligibility and its scoped zero result stay unchanged.
The source-grounded producer shape is only the exact entry-start prefix
`export const __rspack_esm_ids`. Every other bounded symbol occurrence is a lexical
candidate, including appearances in comments or strings; no parser, consumer or
runtime binding is claimed. Counts use physical byte positions. Exact physical
ranges are searched once through a bounded range/owner map while logical aliases
remain separate. A shared JS range can contribute one physical match but cannot
provide an arbitrary entry identity or excerpt. Non-JS, linked and unpacked payloads
are excluded, and no archive parse, file open, mapping or outside-prefix read is added.

Only one observed OTHER occurrence reportwide, owned by exactly one logical
validated JS entry, may use a remaining combined16/source slot after every old
RPC/module/loader/entry-prefix observation. The new stage has its own explicit
32KiB reportwide window allowance, separate from the existing entry-prefix32KiB
allowance. Each side is at most16KiB, total at most32KiB, clipped to the validated
entry and existing map. At most one provisional new window is read; a later
physical candidate discards only that new context and permits no later context
read. Strict UTF-8 failure produces a fixed reason without replacement or retry.
Source `runtime_symbol_observations`/`runtime_symbol_capture` and root capture
record physical/logical counts, bytes/ranges searched, partial coverage, uncertain
identifier boundaries at the map edge, ambiguity, omitted slots and read budgets.
All observations remain unresolved with lexical/runtime-binding/mapping/definition
flags false. A uniquely observed candidate in incomplete mapped coverage is not a
claim of global uniqueness, a loader mapping, setup readiness or native acceptance.
All previous report fields remain identical after removing only these additive
fields. Real canonical fixtures cover aliases, entry boundaries, UTF-8, partial and
shared byte caps, source count, strict index refusals, all16-slot priorities and
single real open/map/parse behavior. No native journey, baseline, first command,
settings assertion, deadline, production code or pin changes.


A further additive `runtime_symbol_member_capture` (root/source) and source
`runtime_symbol_member_observations` refinement reuses ONLY the already accepted
ASCII-bounded symbol matches in that same physical-range loop. It requires an
immediate dot INSIDE the validated entry, without fixing the receiver identifier.
No whitespace/bracket grammar, filename parser, source parse or additional scan
is introduced. The immutable official Rspack
[consumer template](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/runtime/module_chunk_loading.ejs#L1-L25)
reads this member once normally and twice with optional HMR. Its bare local uses
are different lexical shapes. The
[ESM generator](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/module_chunk_format.rs#L162-L180)
is consistent with the previously observed ESM output. Exact pinned compiler
version/options and runtime binding remain UNKNOWN; comments/strings can match,
and the existing OTHER occurrences are not classified by these references.

O(1) counters/span per existing physical range retain all dot-member positions.
Globally exactly one physical candidate ENTRY and one logical JS owner are required;
multiple member reads within that entry, including optional HMR, form one candidate.
Aliases never supply a representative identity. The full span includes every dot
through the final symbol end; a span above32KiB yields no excerpt. With remaining
budget R=32768-span, before=min(16384,R//2) and after=min(16384,R-before), the single
window is clipped to entry/map while keeping the whole span. Strict UTF-8 is tried
once without shifting, replacement or retry. Unavailable earlier maps are not reopened.

This refinement runs LAST, using a free combined16/source slot. It can read only
when the unchanged broad global candidate count is already>1 AND broad bytes
read are0 AND refined bytes read are0. The broad total is monotonic: once>1, its
existing ambiguity return prevents every later broad read. Any previous broad
read, even discarded or UTF-8-failed, blocks refinement. Broad+refined therefore
share ONE32KiB reportwide runtime window allowance; new shared-total metadata
records actual broad+refined bytes without reusing old counters. The old entry-prefix
32KiB allowance remains separate. Later entry/global ambiguity clears ONLY the new
provisional context and never reads another window. Counts, span/nulls, fixed
refusal reasons, coverage, slot omission and unresolved/false binding flags stay
explicit. All old26 broad fields and every prior array/context/count/coverage/
truncation value remain identical after removing only the new member fields.
Real canonical fixtures cover normal/HMR spans, lexical forms, physical/logical
ambiguity, whole-span limits, UTF-8/map/source/discovery boundaries, shared budget,
all16-slot priorities, excluded payloads and one real open/map/parse. All prior277
cases/assertions remain a byte-identical prefix. No mapping, readiness or native
settings fix is established; baseline, first commands and strict native assertions
stay unchanged.


A separate additive `runtime_symbol_key_capture` (root/source) and source
`runtime_symbol_key_observations` query now checks the UNCHANGED525659 property
regex only after each existing deduplicated physical JS range's symbol loop,
and only when that range had an accepted dot-member occurrence. This explicitly
adds one bounded matching pass per such range, not per member/HMR use or alias.
Searched bytes are recorded and remain a subset of the existing shared256MiB
mapped prefix. O(1) key/member count and min/max state per range reuses the same
validated owner/index/map. No candidate array, wider JS eligibility, parse, open,
mapping, outside-prefix read, value parser or filename rule is added.

The immutable Rspack
[loading template](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/runtime/module_chunk_loading_with_loading.ejs#L10)
passes chunkId to the reference filename resolver before importing/installing;
its [generator helpers](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/utils.rs#L167-L268)
can emit JSON-ID-keyed maps. The
[filename generator](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/get_chunk_filename.rs#L371-L484)
also supports literal/ternary/static/direct-ID forms and hoisted/separately
exported mappings. Exact pinned compiler/options/render mode remain UNKNOWN.
A scoped missing property is not disproof, and entry-local co-occurrence establishes
no actual resolver binding, filename, mapping or readiness; strings/comments can match.

Capture requires ONE observed physical co-occurrence entry globally and ONE logical
JS owner. ALL matching key tokens, including quotes, form the key span; over32768B
refuses instead of selecting a subset. The balanced key-centered32KiB window uses
at most16KiB per side and entry/map clipping, retaining every key. Strict UTF-8 is
attempted once without shifting/retry. ALL member uses/count/span describe ONLY
that selected entry, not unrelated member entries. Member span stays numeric and
may be outside context; `member_span_in_context` is literal bounds containment,
not binding. Ambiguous candidates expose no selected identity or unique spans.

This LAST-priority stage uses only a remaining combined16/source slot. It reads
only when broad globalcount>1 AND old member physical-entrycount>1 AND BOTH old
actual read counters0 AND newread0. Those monotonic old ambiguity counts prevent
future original runtime reads. Any prior discarded/UTF-8-failed old window blocks
capture. Broad+member+key actual reads share ONE32768B runtime budget. Old member
`shared_runtime_context_bytes_read` retains its original TWO-stage meaning;
NEW `total_runtime_context_bytes_read` reports all THREE actual stages. Old separate
entry-prefix32KiB stays untouched. Later co-occurrence ambiguity discards ONLY new
context/identity/spans and never reads another; earlier maps are never reopened.
Every old23 member field,26 broad fields and old array/context/count/coverage/
truncation value remains EXACT after removing only the new key-query fields.
Current320 component cases/assertions remain a byte-identical prefix. New canonical
cases cover four member entries/one key entry, selected HMR counts, distant members,
all-key spans, aliases, hoisted/nonmember scoped zero, strict UTF-8/partial map,
shared prior-read/slot gates, source/discovery/byte caps and one real open/map/parse.
No native/UI/baseline/first-command/settings assertion/deadline or product change.


`bundled_plugin_lifecycle` now accepts the explicit Python harness keyword
`runtime_context_policy`, with fixed values `key-v1` (default), `member-v1`, `getter-v1`, `tail-v1`, `span-v1` and `pair-v1`.
An omitted or explicit `key-v1` preserves the ENTIRE legacy report exactly:
no policy marker, alternate empty fields, changed counters or replacement window.
Unknown policies fail before I/O without echoing arbitrary input. This is not an
app setting/environment/workflow option and is never inferred from a pin, hash,
path or platform.

`member-v1` is an ALTERNATIVE final co-occurrence window, chosen BEFORE its only
read. Root `runtime_context_selection` labels policy/member-v1 and
key_context/not_requested. Instead of the legacy key-focused field family, this
mode emits `runtime_symbol_key_member_capture` (root/source) and source
`runtime_symbol_key_member_observations`, with context_focus/member-v1 and a distinct
reference kind. No key window is read then deleted or relabeled. One report still
uses at most one final window/slot under the SAME32KiB total runtime budget and16
observations/source. Capture read counts are actual selected-window bytes; the
THREE-stage total and old TWO-stage shared counter retain their meanings.
Original RPC/module/loader/prefix/broad/member fields/priorities are unchanged.
Artifact readers must honor the explicit mode marker: absent legacy key fields
mean not_requested in member-v1, not missing source or a failed key read.

Selection reuses the same unique physical/logical key/member co-occurrence entry,
all numeric counts/spans and matching passes. Every old eligibility guard remains,
including the key-span limit. Member mode additionally requires ALL selected-entry
member uses to fit32KiB; its balanced member-centered window keeps<=16KiB padding
per side, clips to entry/map and decodes strict UTF-8 once, without rebalancing,
retry, mode fallback or second read. `member_span_in_context` must be true;
`key_span_in_context` is a literal containment bool and may be false. Neither
establishes binding. Both old ambiguity thresholds/read0 gates, remaining-slot
priority, alias/global/provisional/unavailable-map refusal and separate old
entry-prefix32KiB allowance stay unchanged. Unused bytes never fund another read.
No extra scan, parse, open, map, member access or filename/value parser occurs.

The prior member-focus increment added ONLY a static member-v1 keyword at their existing
prebaseline observation call, leaving call/artifact count and every native prompt,
send, single baseline, first command, settings assertion, guard and deadline exact.
macOS also has the approved whitespace/trailing-comma reflow of that existing
outer record statement. Entire old journey ASTs recover after removing only the
keyword; source outside the approved call/record spans and all assertion bodies
remain byte-identical. Whole-file hashes intentionally change for these two files.
That member-focus increment kept375 component cases/assertions as a byte-identical prefix. New real
canonical cases verify default equality, single-window member mode, HMR/spans,
clipping/UTF-8/no fallback, aliases/global/prior-read/slot/privacy/resource caps and
one open/map/parse; no native acceptance or resolver/readiness claim follows.

The macOS harness reads only bounded numeric adapter log files under the isolated
home's `.ucode/codex-desktop`, validates their fixed metadata schema and records
per-process results. Raw logs and unrelated files are not archived.
Preflight diagnostics use fixed reason codes and known root-setting labels only;
baseline failure captures the visible UI without changing acceptance assertions.
Task UI/completion failures refresh native parent/child snapshots before recording
bounded public finals, completion states and delegation status metadata. These
exclude prompts, reasoning, developer context, tool arguments and raw outputs;
incomplete turns remain explicitly incomplete. UI result and task assertions remain unchanged.
Task waits use the observed `Scroll to bottom` button when present to reveal the
latest reply, then still require the exact expected AX text within the original
deadline. They do not resend a task or accept native completion as UI evidence.
The unchanged settings-byte check records fixed file/root-key labels and equality
flags on failure, excluding settings contents and paths.
Root labels come from the exact pinned public Codex schema at
[`c40729e`](https://github.com/openai/codex/blob/c40729ea5cf8e947481b130c59807273eda2f8e9/codex-rs/core/config.schema.json);
three extra labels come from the immutable current schema at
[`f70b6e7`](https://github.com/openai/codex/blob/f70b6e7ccc663fff004ce597cfd863d7c40590d1/codex-rs/core/config.schema.json).
Keys outside that closed public vocabulary stay `other`; labels do not claim
pinned runtime support. Protection checks are unchanged.
The one-time command settings baseline follows completion of observed native
config/plugin write RPCs. A bounded private activity snapshot distinguishes pending
writes from their matched native replies; IDs and request/config values stay
private. The setup wait fails if completion cannot be verified within 180 seconds.
Every later setting remains in the same exact final byte comparison. No write is
suppressed, no key is excluded, and functional commands are not replayed.
Usage verification requires a separate read-only check with an explicitly selected
readable profile in the same workspace as the native tests. Resolve required fields
with `WHERE false` before querying exact native test thread/child IDs within bounded
UTC windows. Keep every matching invocation, retry and continuation. Explicit off
requires `DISABLED`; empty attribution is not off. Keep user credentials out of CI
and preserve workspace permissions. Both full native journeys and correlated usage
rows remain required for acceptance; CI does not automate this SQL check.
Spawn-hook evidence retains only approved stage/reason enums. Binding failures add
fixed guard and file-role labels, without paths, IDs, values or exception text.
Report content is transported as literal Unicode; the reply comparison remains exact.
Logs detail uses the latest ID displayed by the native logs table; routing-audit
IDs remain independent evidence and are not passed to the history reader.
Component coverage verifies private binding proofs for integrated hooks and keeps
legacy stale-config guards. It also verifies saved-state bindings across different
helper PATH and launcher contexts without excluding persisted state fields.
The live journey must still prove completed routed and unrouted children; a proof
file alone does not establish routing.
The adapter recognizes app-server after global Codex options; native tests still
require actual tool calls/results rather than process shape alone.

The **CI** workflow calls **Integration** on ready pull requests and hourly/manual `main` runs,
starting alongside unit tests and the existing agent e2e shards. Integration has
no dependency on agent e2e; a failure there does not prevent integration from running.
The final required `e2e` check waits for both suites and requires both to succeed.
On pull requests, integration jobs enforce the run and total limits in
`.github/ci-time-budgets.json` against existing JUnit suite durations plus timed non-pytest
assertion steps, including post-suite version checks recorded in `versions.json`. Package/agent installation and interpreter bootstrap are outside pytest
work. Checkout, setup, artifact uploads and between-step runner stalls are outside this clock. Setup time
and setup-limit overruns remain visible separately; setup overruns produce notices.
Test-work overruns fail every integration job.
The isolated pytest suites load `tests.retry_budget` to mark actual retries in JUnit.
Only a job with that marker receives twice the configured run and total allowance,
once regardless of retry count; both attempts and retry delays remain timed. Jobs without
retries retain the configured limits. Existing job timeouts, setup limits, and non-pytest
budgets (including Cowork desktop tasks) are unchanged.
A PR changing `uv.lock` or `pyproject.toml` receives a notice instead.
Live shard coverage reports each artifact-download interval in the job summary to distinguish
storage delays from other setup work.
The required installation and live jobs run directly on fresh GitHub Ubuntu VMs,
not inside the optional Docker image. A `windows-latest` job runs
the five credential-free checks in `test_installation.py` (installation, CLI,
auth-helper, and local MCP) and
uploads `integration-installation-windows` evidence. It is part of
`All integration tests`.
It installs from public PyPI and npm, needs no credentials, and also runs on
fork PRs. Its actual OS image is recorded in `versions.json`; GitHub can update
the image behind the runner label. The two POSIX version-floor journeys are outside this Windows subset.
It installs only Claude as the runner prerequisite; the five selected checks
exercise ug and its local helpers, not either agent's inference path.
A **Windows headless journey · Claude** job installs the temporary Windows-pinned
Claude version (currently 2.1.323)
on a native Windows runner from public PyPI and npm,
reuses the existing e2e workspace/bearer,
and requires the unpredictable file value in the agent's structured final answer.
It uploads `integration-headless-windows-claude` evidence and is part of the
required gate. Codex's Windows CI
journey is deferred while the npm proxy rejects its package metadata; the runner
still supports explicitly selecting it once the requested package is available.
Desktop model-service subscription relay has component coverage for the background service and
credential selection. The macOS and Windows GUI inference jobs do not configure a subscription
relay. There is no live Desktop GUI relay journey.

The required **Codex desktop inference · macOS** job installs the ChatGPT desktop app from
OpenAI's versioned appcast zip, pinned by version and SHA256 in `integration.yml`, and runs the
`macos_desktop` marker against the managed e2e workspace. GitHub's macOS image pre-grants
Accessibility to the runner's shell, so no permission prompt is needed. Isolated sessions set
`CODEX_SPARKLE_ENABLED=false` so the app's native updater cannot replace the pinned build
between cases. This does not seed onboarding or change the UI interactions. The job uploads
`integration-codex-desktop-macos` evidence. To update the app, take a newer `<enclosure>` from
`https://persistent.oaistatic.com/codex-app-prod/appcast.xml` and its SHA256. The
harness-latest workflow runs the same journeys against the newest appcast build, so it shows
when a bump is due.
The required **Codex desktop inference · Windows** job installs the ChatGPT MSIX that OpenAI keeps
at `codex-app-prod/releases/<version>/ChatGPT-x64.msix`, pinned by version and SHA256 in
`integration.yml`, and runs the `windows_desktop` marker against the managed e2e workspace. It
uploads `integration-codex-desktop-windows` evidence. To update the app, take `packageVersion`
from `https://persistent.oaistatic.com/codex-app-prod/windows-release.json` and the MSIX's SHA256.
OpenAI has re-uploaded some builds a few days after release, so pin one whose `Last-Modified`
matches its `x-ms-creation-time`.
Local native runs use the same runner; Colima/Docker provides a separate Linux
container option. Matching dependency versions does not make those OS environments identical.
Installation jobs need no workspace credentials. The dedicated direct-Anthropic lanes
use the staging SP described above. Other live jobs for same-repository PRs
reuse the existing `UCODE_TEST_WORKSPACE` and `DATABRICKS_BEARER` secrets; the full
Claude lane also passes `CLAUDE_CODE_OAUTH_TOKEN` (the same secret the e2e workflow
uses) for the relayed hybrid CUJ. The dedicated `codex-relay` job maps `CODEX_OAUTH_TOKEN`
to `CODEX_ACCESS_TOKEN` and uses `databricks-protected-runner-group` / `linux-ubuntu-latest`
with the internal package proxies. It is required by the integration gate. Fork PRs run
installation checks only because they cannot receive those secrets.

CUJ7's five journeys collect eight cases in `tests/e2e_cuj/test_cuj7_model_discovery.py`: configured
Claude picker and Codex app-server discovery, fresh Claude/Codex model-location file
tasks, and Claude managed-family-default preservation on launch. The class pins `WORKSPACE_URL` to
`https://dbc-14e376e8-6541.cloud.databricks.com`; the required
`E2E CUJs · CUJ 7 · Unmanaged model discovery` shard uses
the shared `UG_CUJ_SP_CLIENT_ID` / `UG_CUJ_SP_CLIENT_SECRET` credentials, not a workspace
secret. The workspace must publish no `CodingAgentConfig`, expose discoverable `system.ai`
models, and retain the existing models `ug_e2e.models.claude_haiku`,
`ug_e2e.models.claude_sonnet`, and `ug_e2e.models.gpt_luna`; the shared service principal
needs read/use privileges on all three.
The task journeys exercise model selection before and after ug's separator, including
Claude's UG-owned `--model` and its native option. All eight cases reuse the CUJ
session/terminal helpers and check that the workspace remains unmanaged; they never
change remote configuration. Function-scoped sessions keep every launch fresh, mint
a bearer per case, and use shared `revert_machine_wide` cleanup.
Both agents correlate the exact user task to requests for the expected UC service and
nonempty HTTP 200 responses through the shared recorder. Scoped launches also require
the `databricks-model-service-parent-schema` header to equal `ug_e2e.models`.
Claude checks structured `modelUsage`; Codex checks its completed native turn's model.
The preservation case seeds distinct Sonnet and other-family defaults only after the
clean-runner preflight, verifies Sonnet inference and unchanged defaults, then reverts
and removes that input. Recording stops before guarded revert; fixture teardown keeps
cleanup failures separate from task failures. An accidental Opus fallback cannot satisfy
the Sonnet assertion.

CUJ8's one journey (`tests/e2e_cuj/test_cuj8_second_managed_settings_writer.py`, shard
`E2E CUJs · CUJ 8 · Second managed-settings writer`) reproduces a launcher's workflow so ug
changes cannot regress launchers that also write managed settings: each of three sessions
applies a second writer's OS-managed
Claude settings (a launcher's full field set with neutral values, its own `modelPicker` and
opus/sonnet/haiku defaults, OTEL pointed at the CUJ workspace, rewritten only on drift through
`sudo mkdir`/`chattr`/`cp`/`chmod`, leaving `apiKeyHelper`, its TTL, and foreign header lines to
ug), then runs `ug claude --workspace <ws> -- <launcher's Claude args>` in a real TUI with the launcher's
launch environment, including its `subagent_orch_v0_claude_only` routing preset, opens
`/model`, and completes a file task. It requires at most two privileged writes in the first
session and none after, no ug password notice after the first session, no ug warnings or
errors, the writer's picker in `/model`, every writer field unchanged except the ones ug owns,
no discovered defaults in either settings file, the orchestrator context on the task request,
recorded inference served on the writer's Haiku default, and `ug revert` restoring the writer's
file exactly. Deviations: prompts are counted as
privileged writes because CI sudo is passwordless; auth uses the CUJ bearer instead of a
custom OAuth app; ug's default router recipe replaces a server-side one; and
`ANTHROPIC_MODEL=haiku` avoids the gateway's rejection of Claude's Opus 5.5 effort field. The
class pins `WORKSPACE_URL` to `https://dbc-6a91dc96-859b.cloud.databricks.com`, which must
publish no `CodingAgentConfig` and serve `system.ai` Claude models; it serves no Fable model,
so the fable ping-pong itself is covered by unit tests.

The workspace check requires the secret to match
`https://eng-ml-inference-team-us-east-1.cloud.databricks.com` (a trailing slash
is accepted). It never changes the secret or switches workspaces. There is no
separate CI model-selection job; the full agent lanes include scoped model
discovery. Real `ug configure` performs its normal workspace discovery inside
each test; only explicit-model scenarios choose and record a discovered
`system.ai` model as a test argument.
Every ready same-repository PR and hourly/manual `main` run executes **Smoke journeys** and **Full journeys**
in parallel. Smoke runs the Hosted configure/TUI, headless argument, and custom OAuth CLI TUI
journeys for each agent (six cases, two agent jobs per OS). Full excludes the smoke cases,
which run separately on the same OS. Codex 0.156.0 remains the default for installation, smoke, general
full/managed journeys, and dedicated CUJs. Routing cases run in separate required
matrix rows with Codex 0.171.0; dedicated CUJ4 and CUJ7 runners use that newer pin too.
The full selections are disjoint within each agent and OS. Every lane of the
Integration workflow deselects `advisory`-marked cases in one place:
`scripts/run_integration.py` appends `and not advisory` to every `-m` expression
that does not name the marker, so the per-lane markers below never repeat the
clause (the scheduled advisory workflow names it and selects those cases instead):

| Agent lane | Marker |
| --- | --- |
| Claude | `live and claude and not smoke and not codex_smart_routing` |
| Codex 0.156.0 | `live and codex and not smoke and not codex_smart_routing` |
| Codex 0.171.0 | `live and codex and not smoke and codex_smart_routing` |

Managed Codex uses the same marker split on its managed workspace, retaining both-agent
installation in each row. The catalog-fallback routing-off parameter, direct router-hook
contracts, and command/protocol paths that bypass routing retain 0.156.0 coverage.
The existing Windows exclusions for native skill-toggle journeys still apply.
The managed smart-routing lane splits into two balanced shards from recorded case times
(`tests/live_shard.py` and `tests/live_test_times.json`) that run at once, which requires
managed-workspace GPT-6 Sol/Luna ITPM of at least 1M; each shard still validates its own
observed model ledger, and the lane's model set stays disjoint from the basic managed lanes.

An **OpenCode** job (`live and opencode`, two cases) runs alongside them and is part of
the required `cujs` gate.
A second job, **Managed OpenCode self-managed** (`managed_fixture and opencode`, two cases
in `test_ug_agents_self_managed.py`), installs Claude, Codex and OpenCode and runs against the
managed e2e workspace (`E2E_ADMIN_WORKSPACE`) with the injected `managed_workspace_default` config,
which enables Claude/Codex but not OpenCode. It is likewise part of `cujs`.
A **Copilot** job (`live and copilot`, seventeen cases) runs on Linux and Windows the
same way and is likewise part of `cujs`.
A blocking **Antigravity** job (`live and antigravity`, ten cases) runs on Linux only with
the pinned `ANTIGRAVITY_BUILD`; it is part of the `cujs` gate.
A **VS Code** job (`live and vscode`, four cases) runs on Linux only with the
pinned `VSCODE_VERSION` and `COPILOT_VERSION`, installs `xvfb` first, and is part of
`cujs`; its Windows leg (86% first-attempt pass rate on main between 2026-11-30 and
2026-12-03) runs in the scheduled **advisory** workflow instead.

Each lane installs only the agent CLIs it needs (one, except the managed OpenCode lane's
three), once, and runs all its configure, headless,
commands, lifecycle, and applicable app-server journeys. Cases remain serial
inside each fresh VM because configure/revert can touch machine-level settings;
separate runners isolate those writes as well as the PTYs. Full matrix rows run in parallel,
except ordinary Codex Windows: its own job balances all cases across three runners using
`tests/live_shard.py` and `tests/live_test_times.json`, with all three shards running at
once. That requires managed-workspace GPT-6 Sol/Luna ITPM of at least 1M: the replayed
3-shard Luna peak is 492,113 tokens per 60 s. Each shard has about 185 s of recorded tests,
so one wave replaces the two; the replay estimated the lane's case time going from 368.75 s
to 185.34 s. The Full Claude legs remain fully parallel (Windows six shards, Linux two).
Windows weights use each of the 36 cases' maximum duration across runs 46576959447,
46581021523 and 46581303711; six shards keep recorded work at 168–174 s before setup.
The native-usage replay and its partial-coverage caveat
are documented in the [test guide](../README.md).
Ordinary Full Codex Linux also runs two time-balanced shards using run 46561132535's
per-case JUnit durations. Both Codex desktop lanes run independently: managed scenario inputs
are injected locally, and homes, app data, saved CLI profiles and task files live on separate
runners. Neither desktop journey updates shared workspace configuration; both retain their
model-ledger guards. Cases share no workspace state, only inference capacity.
They share that capacity with each other, the concurrently running agent e2e shards,
and other PRs, so rate limits remain possible.
No test retries or assertion changes
compensate for capacity failures. Both matrices use `fail-fast: false` and upload
uniquely named evidence even when the other agent fails.
The **All integration tests** check requires installation, workspace validation, smoke,
all full rows, and all **Managed config** rows to pass for full/live runs. Each tracing
journey is included in its agent's Full lane. The managed lanes do not use `continue-on-error`:
a failure, cancellation, or unexpected skip fails the aggregate check. Manual smoke, TUI,
and installation subsets do not select managed tests and do not require them.
The required `e2e` context waits for the whole integration workflow: every lane,
including the former advisory ones, runs in the one gated call and gates `e2e`.
Manual and authorized fork runs use the same single call. Full coverage
on PRs needs no label or opt-in. The flaky tail (the quarantined Claude Smart
Router toggle journeys and the VS Code Windows leg) runs outside this gate, every six hours on `main`,
in the **advisory** workflow (`integration-advisory.yml`): schedule and manual dispatch only,
no PR event triggers it, and a failure is a red scheduled run that no PR sees.

### Advisory tests

Use `@pytest.mark.advisory` to keep a flaky integration test's assertions while moving
its cases out of required CI. `scripts/run_integration.py` deselects the marker from
every `-m` expression that does not name it; the scheduled advisory workflow selects
`live and <agent> and advisory`. The marker is generic, not Smart Router-specific, and
does not change local pytest outcomes: failures still fail. Local runner invocations
without an advisory-naming `-m` now also exclude these cases; to run them locally,
pass `-m 'live and claude and advisory'` or run pytest directly.

Only the three Claude Smart Router toggle tests (`test_smart_router_routes_claude_subagent_at_launch`,
`test_smart_router_skill_turns_claude_subagent_routing_off` and
`test_smart_router_skill_turns_claude_subagent_routing_back_on`) carry the `advisory`
marker: six variants after the config-version trim. The **Claude Smart Router toggles · Linux/Windows (non-blocking)**
jobs in `integration-advisory.yml` run those cases unchanged, with the pinned Claude version and the
existing e2e workspace/bearer, one OS at a time (`max-parallel: 1`) so they add little
concurrent inference load. The workflow runs on a six-hour schedule (`0 */6 * * *`) plus
manual dispatch; no PR event triggers it and no required job needs it, so failures cost
nothing on a PR while staying visible as red scheduled runs. No skip, xfail, task retry,
weaker assertion, or production routing change is involved. The separate harness-latest
workflow still selects these cases too.

Evidence: [the original Windows failure](https://github.com/databricks/unity-gateway/actions/runs/39822847395/job/119982066996)
and [a matching Linux failure](https://github.com/databricks/unity-gateway/actions/runs/39736474661/job/119684849649)
completed ordinary child work but never displayed a selected routing model. Child startup
roughly 20 seconds after the Agent call suggests route-selection timeout followed by fallback;
the router's exact error was not retained. This is a shared reliability issue, not an
established Windows-specific defect. Between 2026-11-30 and 2026-12-03 the lane's
first-attempt pass rate on main was 88% on Linux and 86% on Windows.

Restore required coverage after route-selection outcome/error diagnostics identify the
failure, the underlying routing/fallback issue is addressed, and repeated first-attempt
advisory runs pass on both platforms: remove the `advisory` marker from the recovered cases (they
rejoin the Full journeys Claude shards and the Managed config · Claude lane), and add
room back to those lanes' time budgets. Keep the
marker, selectors, and the advisory workflow while other tests still use them.

### Opting into harness-latest

The **harness-latest** workflow runs every six hours on `main` (00:00, 06:00,
12:00, and 18:00 UTC), or manually through Actions. It runs marked tests against the
latest Claude and Codex releases, recording exact versions in its artifacts. It covers
CUJ4, routing hooks, skill toggles (including Claude's recipe-header assertions),
and first-prompt banners, including the pasted first prompt. It runs separately from PR
checks, so failures do not block merges.
Its `desktop` suite runs `test_ug_codex_desktop_macos.py` on macOS against the newest
ChatGPT desktop build in OpenAI's appcast. Its `vscode` suite runs the VS Code Claude-to-GPT
switch journey against the newest stable VS Code (version and SHA-256 from VS Code's update service,
so it bundles the newest Copilot Chat) and the latest Copilot CLI. With no hash to pin, it requires `codesign`,
`spctl` (notarization) and OpenAI's Developer ID team before opening the app.
Versions are resolved once for all five suites. A final job sends one success or
failure message using `SLACK_WEBHOOK_UG_CODING_AGENTS_POD`, with both versions and
a workflow-run link on success or a failed-job link on failure (the workflow-run
link if GitHub's jobs API is unavailable).
Setup failures also alert; unresolved versions appear as `unknown`. Slack delivery
errors fail the notification job. `test_integration_contract.py` covers this wiring
and message generation with a substituted HTTP boundary, not live Slack delivery.

Opt in a test or class with `@pytest.mark.harness_latest`, or a whole module with:

```python
pytestmark = pytest.mark.harness_latest
```

Append the marker to an existing `pytestmark` list when present. CI discovers marked
cases under `e2e_cuj/` and `integration/` without workflow edits. Keep existing agent
and workspace markers: `managed_fixture` selects the managed integration runner.
Tests use each runner's existing credentials and installed Claude/Codex CLIs.

### Managed-workspace journeys

The managed lanes run `managed_fixture` journeys (and `workspace_switch`), except `claude_relay`, on the single managed
workspace (`E2E_ADMIN_WORKSPACE`), in per-agent **Managed config** jobs. Every managed config comes
from a JSON file in `tests/fixtures/managed_config/` in the GET shape of one CodingAgentConfig; a
fixture whose content is JSON `null` stands for a workspace with no managed config. Tests select a
fixture with `use_managed_config_fixture(session, name)`, which points `UCODE_MANAGED_CONFIG_STUB`
at the file.
`ug configure --file` (#866) will replace the environment stub; because the inputs are already
checked-in files, that switch is mechanical.

`claude_relayed_smart_routing.json` is the exception: its `claude_relay` test runs in the
live workspace's Full journeys jobs, alongside the existing relay-auth CUJ and with the
same OAuth credential. Its static list contains the existing relay MPS and GLM; the shared
workspace's published config is never changed.

`test_ug_configure_managed.py` uses `managed_workspace_default.json`. `ug configure` applies the
config with no agent selector, and each agent's generated config exposes exactly its static
`model_services` (Claude's `availableModels`/`modelPicker`, Codex's model catalog). The stub takes
the same cache path as a live read (`published` outcome, no timestamp), so the
saved-config replay journey holds unchanged. The Codex case also checks stderr guidance to restart the
daemon after publication, that the shared app config points at the stable catalog, and that a
fresh bare Codex app-server returns the expected visible model before the existing TUI
prompt/input assertion. It does not claim GUI rendering or inference coverage. The `--user`
journey configures only Claude under the injected config: it requires the best-effort warning,
the admin's static models in the user settings, no OS-managed file or machine policy, and a
launch under the saved user scope.

`test_unmanaged_claude_preserves_preexisting_family_defaults` is a live lifecycle journey against
one real workspace. A read-only check first proves that the workspace publishes no
CodingAgentConfig. The test then seeds `/etc/claude-code/managed-settings.json`, runs public
`ug configure`, and requires every pre-existing family default to survive exactly. It checks
settings reconciliation and makes no model-inference claim.

The expected model ids in `test_ug_configure_managed.py` mirror `managed_workspace_default.json`;
update both together. The fixtures reference real securables on the managed workspace (MPS
`main.ucode.dont_delete_ci_company_anthropic_mps` / `ci_e2e_openai_mps`, MCP service `system.ai.github`, skill
`main.default.forkable-meals`), which must keep existing.

The `managed_fixture` journeys use `UCODE_MANAGED_CONFIG_STUB` to short-circuit only the
managed-config HTTP read. The Claude discovery module uses `claude_mps.json`, whose Claude model
source is `main.ucode.dont_delete_ci_company_anthropic_mps` with no static defaults, across all configured/fresh
scenarios. The Codex module does the same with `codex_mps.json` and
`main.default.ci_e2e_openai_mps`. Separate read-only, provider-scoped model-list requests
establish expected IDs independently of the generated agent files. With no authored defaults,
Claude's native cache and replacement picker must match those IDs, preserve catalog display names,
and show a model in a numbered picker row alongside its admin header.
Codex's scoped and stable catalogs, ug-launched app server, and fresh bare app server must match
its independently fetched IDs. The configured Codex journey subsequently runs real `ug revert`,
verifies that the shared pointer and stable catalog are gone, and checks that a user-owned setting
survives. These requests send no inference prompts. Both agents must reject personal source
overrides. This checks desktop startup configuration and cleanup, not GUI rendering or inference.
Codex state comparisons exclude `.codex/tmp/arg0` and `.codex/tmp/arg0-linux`, the disposable
executable links recreated by version checks. The links can point to hundreds of MB, so they
are excluded before reading file contents. Persistent agent files stay compared byte for byte.
The configured Claude Case 1 also restarts in the same home, requires a fresh gateway cache
timestamp, and reopens the model picker. This checks cache refresh, not inference.
In addition, `test_ug_configure_managed_codex_catalog_fallback` injects the intentionally nonexistent
`system.ai.gpt-99`, keeping it out of the real workspace while launching Codex through that
workspace on the valid default model `system.ai.gpt-5-6-terra`, with `system.ai.gpt-6-luna` as a
second model so route validation has two supported options. With legacy smart routing off and
on, it opens the real Codex `/models` picker and requires that injected custom-catalog model
to be listed. The fixture itself has no managed smart-routing setting.

The Claude parent-schema defaults case expects discovered numbered GPT models to carry
`[1m]` in the picker and retain its catalog display label.
Both Claude defaults cases read the actual machine settings file for Linux,
macOS, or Windows directly with Python; all default, header, and picker assertions
apply to both per-user and machine settings.

The smart-routing banner journeys inject static Claude and Codex model lists with
`smart_routing` enabled in the agent config, run `ug configure`, then launch the real TUI with
`first_prompt_and_subagent_no_orch_v0` and submit one small file task, asserting the
"Using Unity Gateway Smart Router." banner naming the selected model, a routed answer completing
the file task, and normal exit. The Claude journey has a pasted twin that submits the same task
as one bracketed paste: Claude Code wraps pastes in a `<pasted_content>` marker pair only when
one of its server flags is on, so the twin asserts the transcript holds exactly one pair when
ug logs that it replayed the wrapped body, none when it did not, and never an escaped marker.
The managed default routes Claude and supported Codex subagents
with the orchestrator. The version-aware Codex journey covers old-version fallback and routed child work; the
routing-lane journey additionally requires supported-version routing.

That workspace authenticates as a service principal, so CI mints a short-lived token per run from
these same-repository secrets rather than storing a long-lived bearer:

- `E2E_ADMIN_WORKSPACE`: the managed workspace URL.
- `E2E_ADMIN_SP_CLIENT_ID` / `E2E_ADMIN_SP_CLIENT_SECRET`: the service principal's OAuth client
  credentials. The job passes them to the runner as the standard `DATABRICKS_CLIENT_ID` /
  `DATABRICKS_CLIENT_SECRET`, and `run_integration.py` mints the workspace token.

Run it locally the same way, pointing at the managed workspace:

```bash
export UCODE_TEST_WORKSPACE=https://<managed-workspace>
export DATABRICKS_CLIENT_ID=<sp-app-id> DATABRICKS_CLIENT_SECRET=<sp-oauth-secret>
python scripts/run_integration.py --claude-version <v> --codex-version <v> -- -m managed_fixture
```

To run only the two Claude defaults cases locally, select them by name with the same environment:

```bash
python3.12 scripts/run_integration.py \
  --ug-version checkout --claude-version 2.1.323 --codex-version 0.156.0 \
  -- -k 'test_managed_claude_mps_defaults_accompany_discovery or test_managed_claude_parent_schema_defaults_accompany_discovery'
```

Each job uses fresh consumer dependency resolution. There is no default dependency
matrix. Manual dispatch accepts an
optional `dependency` such as `tomlkit==0.14.0`, equivalent to the local runner's
`--dependency` option. Live agent jobs use Ubuntu 22.04; newer Ubuntu runner
policies prevented Codex's bubblewrap tool from reading even the test file in the
first run. The agent sandbox is not disabled or bypassed.
The workflow consumes the stored bearer; it does not mint or refresh credentials.

Pull requests also run the **User Journey Test Required** policy check. A trusted
base-branch script sends a bounded product and `tests/integration/` diff to a
Databricks-hosted LLM judge using the existing `UCODE_TEST_WORKSPACE` and
`DATABRICKS_BEARER` secrets. The judge also receives the trusted base-branch
`tests/AGENTS.md` policy so it can reject mocked, trivial, or otherwise invalid
coverage. If a change adds or materially changes a user journey without meaningful
integration coverage, the check fails with a CTA to add or update the relevant test
under `tests/integration/`. Set the repository variable
`UG_CI_USER_JOURNEY_JUDGE_MODEL` to a chat-capable `system.ai` model and make
`User Journey Test Required` a required branch-protection check. For an exceptional
bypass, only `@rohita5l` or `@lilly-luo` can post the exact PR comment
`/skip-user-journey-test`. A trusted comment workflow mirrors that authorization to the
visible `skip-user-journey-test` label, causing the gate to rerun. Editing or deleting the
comment removes the label and reruns the gate; manually adding the label does not bypass it.

The separate comment-triggered `/ug-review` workflow runs the pinned Open Code Review
action through the Databricks gateway's Anthropic route. Adding `ug-review` or `code-review` also
requests review on in-repository PRs. Only members and owners can request `/ug-review`.
Fork PRs get Open Code Review only. Polly requires an in-repository head.
`/integration-test <sha>` requires a member
or owner and the full 40-character reviewed head SHA because it runs PR code with CI secrets.
`../test_comment_command_authorization.py` covers the job
conditions with synthetic events, including bare and SHA-bearing commands whose syntax is
then checked by the authorization step. `../test_integration_contract.py` executes that
Bash step with synthetic GitHub CLI responses to check full-SHA approval and rejection,
not live GitHub delivery or contributor classification.
`../test_ug_review_bot.py` covers gateway authentication,
OIDC-authenticated npm-proxy configuration and credential cleanup, and the workflow
contract as component tests. This integration suite does not establish
live review-model access or GitHub comment posting.

For a manual run, use **Actions → Integration → Run workflow**, select the branch,
and set the ug/agent versions. Manual runs execute the complete integration suite.
From the CLI:

```bash
gh workflow run integration.yml -R databricks/unity-gateway --ref YOUR_BRANCH \
  -f ug_version=checkout \
  -f claude_version=2.1.323 -f codex_version=0.156.0
gh run list -R databricks/unity-gateway --workflow integration.yml
gh run watch RUN_ID -R databricks/unity-gateway --exit-status
```

GitHub enables manual dispatch once the workflow exists on the default branch.
Before this PR merges, CI's pull-request event calls the workflow. Missing
credentials or a workspace mismatch fail the workspace job. Expired or invalid
credentials fail the actual workspace calls. Those failures do not count as live
test passes.

## Reproduce and debug a CI failure locally

Use the same runner and the failing job's artifacts. A new developer machine
needs Python 3.12+, uv, Node/npm, Databricks CLI, and its own authorized login for
the CI workspace. Select that local profile explicitly; CI secrets are not downloaded.

```bash
gh run download RUN_ID -R databricks/unity-gateway \
  -n integration-full-claude -D .integration-runs/from-ci
```

Use `integration-full-AGENT` for a full lane, `integration-smoke-AGENT` for
smoke, `integration-installation` for Linux package failures, or
`integration-installation-windows` for native Windows package failures, or
`integration-headless-windows-claude` for the Windows gateway journey. Older runs used
`integration-full-AGENT-GROUP`, `integration-cujs`, or numbered `integration-live-*`
artifacts; download the name
shown on that run. Read `versions.json` for the
exact agent versions, model overrides, entry point, platform and source revision.
For an explicit-model case without a runner override, read its `model.json` for
the exact model used. Basic boot cases require no model arguments. Use
the archived wheel so a changed checkout cannot alter the reproduction:

```bash
python3.12 scripts/run_integration.py \
  --ug-wheel .integration-runs/from-ci/wheels/EXACT_WHEEL.whl \
  --entry-point ug \
  --claude-version CLAUDE_VERSION_FROM_REPORT \
  --workspace https://eng-ml-inference-team-us-east-1.cloud.databricks.com \
  --profile YOUR_E2E_PROFILE \
  --constraints .integration-runs/from-ci/dependencies.txt \
  --npm-lock .integration-runs/from-ci/npm-lock.json \
  --output .integration-runs/repro-1 \
  -- -k test_ug_configure_claude_databricks
```

For an explicit-model failure, also pass the recorded `--claude-model` or
`--codex-model`. For a release run without an archived wheel, use the reported `--ug-version`.
The example replays a Claude case; for Codex use only `--codex-version` and its
test filter. Match the report's selected agents, `pytest_args`, and suite revision
to replay an entire lane; a `-k` filter can reproduce one case independently.
Match Python and Node versions from the report too. `npm-lock.json` replay must
use the same OS/architecture as the original run; add `--platform linux/amd64`
to both `docker build` and `docker run` on an ARM Mac to match GitHub's Ubuntu runner. Changing platforms or
resolving a fresh npm lock is a new comparison, not an exact dependency replay.

Use `-- -m tui` for the six interactive journeys or
`-- -k test_ug_configure_codex_databricks` to narrow a failure. Each rerun needs a new output directory. Inspect:

- `junit.xml` for the failing case and assertion.
- `artifacts/<case>/command-*.json` for the real argv, exit status, stdout and stderr.
- `artifacts/<case>/first-session.json`, `provider-session.json`, or `reopen.json`
  for rendered terminal screens, raw terminal
  output, keyboard actions, exit status, routing logs, and actual agent-session records.
- `install.log` for resolution/bootstrap failures.

If writing a JSON evidence file fails, inspect the CI log for `Integration storage failure`
and `Unwritten integration evidence`. These contain redacted path lengths/stat errors,
volume space and the unwritten evidence tail without needing the artifact disk. Windows
also attempts a 15-second PowerShell inspection of volume/disk status and recent System
storage events, launched from the OS directory. Volume state and the Windows inspection run
once per session, while each failed write still prints its own evidence tail. Inspection errors
are logged, not substituted for the original write failure. No credential files or complete environments are captured;
there are no new task or I/O retries. A lost runner temp volume can prevent later upload
steps from starting, so these diagnostics deliberately use stdout rather than another artifact.

Isolated integration sessions enable the existing `UCODE_RELAYED_PROXY_DIAGNOSTICS`
transport logger for every agent. Headless `command-*.json` artifacts retain its
`[ucode-relay]` events in `stderr`. Interactive runs set
`UCODE_RELAYED_PROXY_DIAGNOSTICS_FILE` to a separate file in the disposable home,
so background diagnostics cannot overwrite the agent's prompt or footer. On exit,
including test failure, the terminal artifact retains the redacted log in
`proxy_diagnostics` alongside the screen and transcript. Other stderr output stays
visible in the terminal. The optional file destination appends events; an unavailable
destination reports a warning and falls back to stderr.
Request IDs correlate upstream-attempt starts, header timings, status codes, response byte counts,
disconnects and transport exception classes. Each event includes a Unix timestamp in milliseconds.
`elapsed_ms` is cumulative from the incoming request's start. Attempt starts follow token/header
preparation. Subtract an attempt's start `elapsed_ms` from its header `elapsed_ms` to measure the
upstream wait. The gap after rejected headers also includes draining the response and refreshing
credentials. The logger excludes request headers, bodies and credentials.
`upstream_transport` events add HTTPX phase names, such as `connection.connect_tcp.started`,
`connection.start_tls.complete`, `http11.send_request_body.complete`, and
`http11.receive_response_headers.started`. Match their request ID and attempt number to
distinguish connection or send stalls from a wait for upstream headers. Trace payloads,
including headers and exception messages, are excluded.
Antigravity's native stream-json events remain in headless
command `stdout`; its raw native logs are not archived. These diagnostics do not
change agent timeouts, task retries or success assertions.

Unknown onboarding screens fail with their actual screen text. Update terminal
selectors only after confirming the agent's intended UI changed; do not seed its
onboarding state or relax the prompt/task assertions. Test homes are deleted after
each case; redacted diagnostics remain. For manual interaction, configure a fresh
home with the same installed binaries and recorded public CLI arguments.
Definitive API errors and the client's exhausted retry limit fail the TUI wait
immediately with the actual screen. A transient 429/503 while the client is still
retrying is not treated as terminal; the suite adds no task retries of its own.

## Colima / Docker

Docker is an optional installation/command-check environment, not a guaranteed
replacement for the native Linux live suite. Default Colima/Docker security
policies can reject Codex's user namespaces; the image also lacks `sudo` needed
by machine-level configure/revert journeys. Do not disable the agent sandbox or
use privileged/unconfined containers to turn these into passing results. Use a
clean Ubuntu 22.04 VM for the complete live run below.

Colima provides the Linux Docker engine on macOS. The optional image pins the
Python, Node, uv, and Databricks toolchain; the same runner selects ug and agent
versions inside it. Build from the repository root:

```bash
colima start
COPYFILE_DISABLE=1 tar --format=ustar --exclude=__pycache__ --exclude=.pytest_cache \
  -cf - scripts/run_integration.py tests/integration tests/fixtures | \
  docker build -f tests/integration/utils/Dockerfile -t ug-integration -

# Reuse the same e2e variables. Credentials are passed at runtime, never built
# into the image. The named volume keeps results after the container exits.
docker volume create ug-integration-results
docker run --rm --init \
  -e UCODE_TEST_WORKSPACE -e DATABRICKS_BEARER \
  -v ug-integration-results:/results \
  ug-integration \
  --ug-version YOUR_RELEASE_VERSION \
  --claude-version 2.1.323 --codex-version 0.156.0 \
  --installation-only
```

Use a new results volume for each run, or pass a new `--output /results/NAME`.
To test a checkout, build a wheel on the host (`uv build --wheel`), mount the
wheel directory read-only, and pass `--ug-wheel /wheels/FILE.whl` instead of a
release version. The image deliberately contains no source checkout or host
agent configuration. Record the built image digest when sharing a reproduction;
native runs also depend on the host's OS and toolchain.
The explicit build archive includes only the runner and integration files, even
with legacy Docker builders that ignore per-Dockerfile ignore rules. It also
omits macOS extended attributes that Linux cannot unpack.

### Complete local checkout run on the Databricks network

Run from the checkout root in Bash on a clean Ubuntu 22.04 machine/VM with
Python 3.12, uv 0.13.5, Node 22.19.0/npm, Databricks CLI 1.9.0, `sudo`, and
`bubblewrap`. Install bubblewrap with `sudo apt-get install bubblewrap`. Verify
the normal sandbox before starting:

```bash
bwrap --ro-bind / / --unshare-user --proc /proc --dev /dev /usr/bin/true
```

On macOS, Lima can supply a separate VM with no host mounts:

```bash
limactl start --name ug-integration --plain --cpus 2 --memory 4 --disk 12 \
  --yes template:ubuntu-22.04
limactl shell ug-integration
```

Install the prerequisites and copy/clone the checkout inside that VM. On recent
Apple Silicon, the original Ubuntu 22.04 ARM kernel can crash `cryptography`
with `Illegal instruction` before ug starts. Install Ubuntu's supported
`linux-generic-hwe-22.04` package and restart the VM. Do not work around it by
altering Python dependencies or weakening tests. Linux/ARM is not an exact
replay of GitHub's Linux/AMD64 environment; the run records its actual platform.

Use your authorized login and explicitly selected profile; never download CI
secrets. The runner builds the checkout wheel and isolates the installed agents,
ug, test dependencies, and per-case homes:

```bash
set -euo pipefail
integration_profile=eng-ml-inference-team-us-east-1
integration_workspace=https://eng-ml-inference-team-us-east-1.cloud.databricks.com
integration_index=https://pypi-proxy.cloud.databricks.com/simple
integration_registry=https://npm-proxy.cloud.databricks.com/

# Keep this setting on both login and token retrieval when using plaintext storage.
export DATABRICKS_AUTH_STORAGE=plaintext
databricks auth login --host "$integration_workspace" --profile "$integration_profile"
export DATABRICKS_BEARER
DATABRICKS_BEARER=$(databricks auth token --host "$integration_workspace" \
  --profile "$integration_profile" --output json | jq -er '.access_token | select(length > 0)')
uv run --no-project --python 3.12 python scripts/run_integration.py \
  --python 3.12 --ug-version checkout --workspace "$integration_workspace" \
  --default-index "$integration_index" --npm-registry "$integration_registry" \
  --claude-version 2.1.323 --codex-version 0.156.0 -- -m 'live and not anthropic_mps'
unset DATABRICKS_BEARER
```

This runs the live cases assigned to the original e2e workspace. Run the direct
Anthropic cases separately against their staging workspace as described above.
For the eight installation checks, run the same
runner/version/index arguments with `--installation-only` and omit `-- -m live`;
no bearer or workspace is needed. Results remain under `.integration-runs/`.
Each invocation needs a new output directory; an existing one is rejected.
The runner returns nonzero on installation or test failure.

The runner uses uv/npm's built-in HTTP retries (two retries each). Direct Antigravity
and VS Code archive downloads share a helper with three attempts, 2/4-second backoff,
and a 300-second socket timeout per attempt. Interrupted archives restart from scratch;
certificate and checksum failures still fail immediately. Existing installer tests retain
checksum/extraction coverage; retry-specific automated coverage remains a gap.
Live upstream validation is separate.

Do not drop the mirror flags if public registries resolve to `127.0.0.1` or return
`ECONNREFUSED`. The runner deliberately ignores host `.npmrc` and resolver settings.
Outside the Databricks network, use reachable package indexes explicitly instead.

The Auto picker journey in `tests/e2e_cuj/test_cuj4_smart_routing.py` checks the prompt
hint after a Claude main-model switch and verifies that the selected model serves a file task
both before and after restart. Its Codex case chooses Auto and a main model in the native
picker, then verifies completed gateway inference on that model. Native component tests
open a saved custom alias and check the window displayed by `/context` with a catalog
limit and an explicit preference.
Launch-settings tests cover missing and out-of-range limits and unreadable native settings.

Auto cleanup component tests cover the copy-on-write transformation, configure/revert
ordering, restored private and managed backups, saved native model resolution, restrictive
allowlists, command scopes, symlink preflight, retry after a failed native write even when
restore has removed the source mapping (with and without workspace state), and the
exact-version plus effective-routing provisioning gate. These cases exercise temporary
settings through the real Python lifecycle; they do not establish live gateway coverage.

The Auto chooser's native component tests cover selecting from the full catalog, cancellation,
quiet saves, and stale selections after
a model command or session end. Claude 2.1.290's plugin test runner lacks a
`session.append` implementation, so these component tests do not cover picker-confirmation
ordering, picker cancellation, native effort transcript
preservation, or prompt interruption. The chooser has no
effort controls or internal effort commands.

The same component suite covers static Auto cache warnings at the final main-model choice,
including unchanged models, fresh sessions, inactive preference edits, cancellation, stale
answers, and preserved hook decisions. Native TUI checks use a controlled local response
fixture to populate token accounting; they do not establish gateway cache hits or cost.

Hidden subagent-model display has component coverage for Claude/Codex verification
notices, restored native labels, missing-model warnings, and parallel streamed calls
that still route at launch. CUJ4's delegated journeys reject verification notices too;
its no-delegation status-band matrix omits the two blind presets, whose toggle behavior
is shared with the existing orchestration preset. These additions have no live run evidence.

Native launch-option component tests (`native_claude/test_mod.py`) check two real Claude
processes with different resolved routing baselines. Python cases cover Claude-specific presets,
unknown selectors, and absent versus empty flags. These checks do not establish gateway/TUI coverage.

CUJ 4's delegation journeys open `/smart-router logs` for every Claude preset, require a
nonzero session routing count, and close the pane before exit. This includes presets that
hide inline model details; these live log-pane checks have not been run locally.
Its status-band journeys check Claude's visible ON/OFF status band and routing scope
before work and after off/on toggles. Checks ignore terminal styling and trailing
UI controls; offline cases reject stale states, wrong scope, and command confirmations.
Its Auto selector journey also covers a non-replacing managed picker without managed
aliases or an allowlist, completed inference, and unchanged machine-wide settings.

The plugin test host runs without a process capability, so the mod's session-control call
is covered by the live skill-toggle journeys rather than `claude plugin test`; native
component tests stub the subagent routing process protocol. No component
check asserts that the launch paths withdraw the skills.
`../native_claude/test_routing_resume.py` separately runs native commands and the real
controls CLI across process restarts. The same conversation retains an accepted OFF
choice without collecting feedback again; ON removes that choice, and a fresh conversation
keeps the launch default. Auto ignores that ordinary-mode choice. It makes no model
requests. Live routed-child behavior and the terminal resume workflow remain separate
validation gaps.
The TypeScript launch test also checks event/result forwarding. Separate cases cover
denied-write rollback, invalid request bodies, disabled launches, and body-merge validation;
no simulated subprocess success is used to claim toggle coverage.

`integration/test_ug_smart_routing_hooks.py` checks `smart_router_recipe_name` in its existing
Claude skill-toggle journeys. The recorder forwards to the real workspace, configured
through public `ug configure --workspace <recorder-url>` without hand-writing ug state.
Checkpoints and each calculation's unique marker correlate parent/child inference
requests to the launch, off, and back-on phases. All matched tool-capable inference payloads must carry the
launch recipe, `DISABLED`, then the launch recipe again, omit the recipe header, and reach non-empty HTTP 200
responses, with only the existing verified native compatibility retries accepted.
The same requests must carry the orchestrator's Agent/Task guidance only while
orchestration is active, with the native "When in doubt, don't spawn" advice absent.
Background completion and native follow-up guidance must remain present, including
instructions to end the current turn and wait for a later completion notification.
Native request-construction component checks also compare the Agent schema across
native commands, CLI session toggles, and native toggles after resuming a saved
prompt-snapshot fixture. They also check ineligible launches; their
unauthenticated requests are not live inference coverage.
The expected launch recipe comes from the recorded routing request, so a default
recipe change does not require editing the test.
Local Claude mod confirmation replaces the old saved-control-file/assistant-turn wait;
Codex retains its CLI control-file checks. No extra TUI sessions or tasks are added.
Clear/reload, compaction, and denied-write rollback are not independently checked.

Subagent-routing failures have shared warning coverage in `test_codex_routing.py`;
the live hook journeys retain their routing assertions and include stderr when no
decision is returned. This diagnostic coverage does not prove routing service health.

Smart-routing scenarios use checked-in model menus assigned to the explicit CI
workspace. Codex uses one fixture (GPT-6 Sol / Luna) in both CI workspaces. Claude uses DeepSeek V4.1 Flash / Sonnet 5.5 / GLM 5.3 Flash / Sonnet 4.6.
Direct hook inputs share the US fixture; managed TUI inputs use their workspace's
fixture. No workspace is auto-selected or modified. All real routing, native notice,
audit correlation, and child completion assertions remain required.

Routing-toggle journeys wait for the child's own persisted assistant answer, in addition
to the parent answer. A parent reporting the expected value while the child is still
running cannot satisfy child completion. The wait is bounded and still fails on timeout.

Codex routing-display unit coverage accepts a generic child label only after the tagged
prompt and before the next prompt, requires the expected orchestration state, and
rejects stale or unrelated panels. Live audit correlation and child answers remain required.

After Codex compaction removes a prompt, display correlation may instead use the
native Spawned row immediately following the routing box. Unit checks reject later
answer text, intervening prompts, and nonadjacent or unrelated spawn rows.

Browser MCP review regressions check stale ACTIVE credentials wait for a changed credential
or an observed non-ACTIVE state, pending provisioning continues, and missing services fail
before browser launch even with a cached workspace ID. Polling bounds each HTTP call
by the remaining deadline and never reports success from a late response. These component tests control external boundaries
and do not establish live browser sign-in or endpoint availability.

Pre-browser credential reads retry transient HTTP/network failures twice before reporting failure.

Credential validation rejects malformed initial responses before browser launch and non-string
states during polling. The browser subprocess runs Python in isolated mode.

MCP review regressions cover bounded connector descriptions with a complete body list,
malformed upstream tool entries and slow metadata
discovery while unrelated replies continue. Failed metadata discovery retries naturally
on the next operation, without a cache or cooldown. These are component
checks, not native Cowork invocation or live provider sign-in.

Proxy startup has component coverage in `../test_mcp_proxy_cli.py` and shared-process
coverage in `../test_mcp_proxy_shared.py`. The latter runs real relay/backend processes
against a local HTTP MCP peer, checking concurrent session isolation, credentials,
headers, EOF/reset disconnect diagnostics, crash recovery, local authentication, idle
shutdown, and sign-in output with native line endings. On Windows, an observer
checks the actual backend has no visible console window using native console and
window APIs, followed by successful client tool calls using a real external bearer
command. The command returns fresh credentials and records its own console visibility;
auth subprocesses must have no visible window too. Isolated Python environments run
with `pythonw.exe` present and absent, while the backend keeps `python.exe` and a
hidden console that its auth subprocesses inherit. The external bearer path also has
cross-platform process coverage. A real MCP SDK server rejects a `tools/call` without
its declared `Mcp-Param-*` header, then accepts the proxied call after the proxy learns
the annotation from `tools/list`; the test also starts with a stale parameter header to
verify the proxy rebuilds it. The proxy uses the SDK's name-bearing method table and
retains a fallback for SDK 1.x. These checks do not establish live gateway or Desktop GUI
coverage.

Desktop connector component checks cover `toolSearchEnabled: true`, native stdio registration,
removal of plugin MCP declarations on repeated setup, preserved skills/hooks, registration before
the first Cowork session, last-connector removal, and profile rollback on plugin failure.
Missing, malformed, and other-workspace profiles leave plugin setup untouched.
Installed-CLI Desktop journeys read MCP commands from `managedMcpServers` and require the
installed plugin to contain no duplicate servers. These checks do not prove Desktop GUI
tool search, reduced context usage, or native connector consent.

See [routing explanation component coverage](../README.md#routing-explanation-coverage)
for the native pane and optional service-response checks.

Routed child identity regressions cover model-visible launch context, original-result
preservation, reversed parallel completion, missing model information, denied/failed
spawns, and native role menus. Native auto-mode tests verify both foreground and
background Agent calls deliver the host-reported model to the parent's next request
while preserving reviewed inputs and denials.

`ucode.agents.model_sources` owns schema/provider wildcard dispatch and provider-ID qualification.
`ty` checks the schema catalog callbacks registered in `SCHEMA_MODEL_CATALOGS`.
Copilot schema wildcards use UC model-service entries and the existing Copilot catalog builder,
which includes Claude, GPT, and supported open models while filtering incompatible APIs.
Component tests cover Claude MPS picker labels, Codex MPS labels with dotted versions,
and mixed hosted/provider wildcard models reaching Copilot's registry with their full IDs,
wire APIs and Claude limits. Provider wildcard checks also cover by-tool catalog selection:
Claude expands from the Anthropic catalog and Codex from the Codex catalog whatever the
service's provider type, while other tools keep provider-based selection.
These checks use controlled discovery responses.
Claude picker description checks cover static and discovered gateway aliases with seven- and
eight-digit hashes, clean fallback descriptions, preserved explicit descriptions, request IDs and
context hints. Shared unwrapping checks leave malformed aliases unchanged. Native TUI rendering
is not covered by these component checks.
Launch fallback, workspace-cache isolation, and wildcard configure failures lack dedicated
component coverage. Dedicated CUJ9 collects 23 installed-agent cases for mixed sources,
qualified MPS inference and native Claude/Codex savings usage on its separate workspace.
The published configuration enables smart routing only for Claude Code; the usage cases
explicitly enable it for both. The workspace directly publishes its configuration as of 2026-11-16;
tests validate it without a local configuration artifact. Claude and Codex use custom
defaults, while Copilot uses hosted `system.ai.gpt-6-luna`. 20 of the 23 cases are active;
the three Copilot per-source inference cases are skipped (gap) pending AIGTWY-5588.
These are implemented assertions, not a live pass. See the
[CUJ9 published configuration and run command](../e2e_cuj/README.md#model-sources-in-cuj9).

| CUJ9 journey | Observable evidence |
| --- | --- |
| Claude, Codex, and Copilot discovery and defaults | Exact native Claude/Codex picker inventories without an Auto row under the managed default, Codex model/list, active Copilot registry IDs and wire providers, followed by completed native TUI tasks on custom Claude/Codex or hosted Copilot defaults and exact-model HTTP 200 inference |
| Explicit inference on every source model | Hidden-value tasks on MPS deep links, custom model services, schema wildcards and a provider wildcard; Codex and Copilot send no routing request |
| Claude and Codex Smart Router usage on each source | Completed exact-model TUI inference, then the native usage pane or completed native tool result without an unavailable estimate |
| Claude-only delegated task | At least one routing request; every `routes:select` request names the task, offers Claude models from the expanded catalog, and has its own HTTP 200 response selecting one offered model. Native recovery may issue additional requests; the child and parent must complete their answers |

Antigravity MCP web-search evidence compares homepage slash variants and ignores
`utm_source` attribution while retaining the completed-call and official-URL checks.
Closing Markdown may be followed by sentence punctuation; literal URL punctuation remains.
Offline regressions in `../test_integration_evidence.py` reject different schemes,
hosts, pages, meaningful queries and fragments. They do not establish a live MCP pass.

Configure loading indicators: skill download component coverage verifies the shared spinner
starts before bundle requests and reports completed/total downloads. MCP and skill
reconciliation behavior retains existing component coverage; terminal appearance is not an E2E claim.

## Cloud Sandbox launcher

`ug cloud` component coverage lives in [tests/README.md](../README.md#cloud-sandbox-launcher).
The opt-in live driver `tests/cloud_live.py` and the pytest suite `tests/cloud_integration/` create
billable Sandboxes and are not part of this suite.

GitHub Copilot seat relay journeys carry the `copilot_seat` marker and run in their own non-blocking
lane. They need `main.ucode.ci_e2e_copilot_seat_relay_mps`, a Model Provider Service that relays
Copilot seats and must exist on the e2e workspace (override it with `--copilot-seat-provider`), and
a GitHub token for an account with a Copilot seat (`COPILOT_SEAT_GITHUB_TOKEN`, a repository secret
that the runner passes to Copilot CLI as `GH_TOKEN`). `test_ug_copilot_seat_relay.py` completes a
headless task through the relay with a plain HTTP proxy named in the environment and shows nothing
bound for ug's loopback relay reaches the proxy, and that neither the Databricks bearer nor the GitHub token lands in ug's or
Copilot's files. `test_ug_copilot_vscode_seat_relay.py` configures a stand-in VS Code install and,
on Linux, starts ug's runtime wrapper the way VS Code would, checking the bundled runtime's
environment; the real `code.cmd` and `ug.exe` chain on Windows remains a manual check.
`test_ug_copilot_plugin_isolation.py` (plain `copilot` marker) installs ug's desktop-app plugin into
the Copilot home with the step configure runs once it finds the app, turns Copilot's experimental
features on, and shows a `ug copilot` session still completes on its Databricks model while the
plugin's extension records that it was not under the app. None of these drive the real desktop app.

`test_ug_copilot_app.py` (marker `copilot_app`) drives the real GitHub Copilot desktop app on macOS
and Windows in its own non-blocking lanes, **Full journeys · Copilot app · macOS** and **· Windows**.
`scripts/run_integration.py` collects it only with `--desktop-app`, because it installs the app,
and the fixture refuses to install or replace the app (and so to quit a running one) unless
`UG_INTEGRATION_COPILOT_APP_REPLACE=1`, which only these lanes set; a local run on a machine whose
installed app may be replaced sets it too.
Each run tests the latest app release, so the lanes report its compatibility with ug: the job
resolves `github/app`'s latest release through the GitHub releases API, takes its asset (the
macOS arm64 `.zip`, the Windows x64 NSIS `setup.exe`) and the SHA-256 `digest` GitHub publishes
for it (failing when there is none), writes the version and digest to the job summary, downloads
the asset, checks the digest and caches it under that digest in `UG_INTEGRATION_COPILOT_APP_CACHE`.
The fixture checks the digest again, installs it (`ditto` into `/Applications`, `setup.exe /S`
per user) with only the OS variables the installer needs, so it never sees the suite's
credentials or the app login, asserts the installed version is the release's and records both in
`copilot-app-install.json`. A local run without `UG_INTEGRATION_COPILOT_APP_VERSION` and
`UG_INTEGRATION_COPILOT_APP_SHA256` resolves the latest release itself. The app's own updater
stays on: with the latest release installed it finds nothing newer, and if a release lands during
the job, the app may update itself. Every launch asserts the installed app is the release or newer
and records each version seen (`copilot-app-versions.json`); when the app quits to install an
update, the driver waits (up to 5 minutes) for the install to settle and reopens the app unless the
updater already did.

The fixture launches the app signed out and waits for its sign-in wall and its migrated
`~/.copilot/data.db`, then signs it in by restoring a dedicated test GitHub account's login from
`UG_INTEGRATION_COPILOT_APP_LOGIN` (the runner passes the `COPILOT_APP_LOGIN` repository secret):
JSON with `token`, `account_id`, `login`, `host`, `client_id` and `scope`. A missing or malformed
login fails the test after the signed-out wall. The restore adds the token where the app's
keyring store reads it and a minimal `accounts` row; onboarding is not seeded:

- macOS: a generic password (`service=github-copilot-app`, `account=<account_id>`) in a fresh,
  unlocked keychain in the scratch home's `Library/Keychains`, made the user default (Security
  resolves keychains from `HOME`). It is added through `security -i` on stdin, with the app's team
  in its partition list so the app reads it without a prompt.
- Windows: a generic credential `<account_id>.github-copilot-app` (user name `<account_id>`, the
  token as UTF-16), removed at teardown; a removal that fails for any reason but the credential
  being gone fails the test after the rest of teardown. The Windows app resolves its home from the user profile
  rather than `USERPROFILE`, so the fixture sets `COPILOT_HOME`, which ug also honors.

To capture a login, sign the app in once with a device code in a fresh home, then read the token
and the `accounts` row; a UI sign-out does not revoke the token at GitHub.

The journey presses "Continue as" and then Skip on "Connect your work", runs
`ug configure --agents copilot` with a saved token profile in the home's own `~/.databrickscfg`
(ug's app restart does not forward `DATABRICKS_CONFIG_FILE`), quits and reopens the app, and on
macOS waits for ug's plugin to restart it once (its `app-restart.log` and the app's pid). On
Windows nothing the app starts can reopen it, so the plugin posts its restart hint instead (the
extension's log says the restart is unsupported, and the app's session events hold the hint), and
the journey quits and reopens the app once more. It asserts `ug status` reports the models registered (with the app's version on macOS only), and the picker's
Model submenu lists the Databricks rows. UIA sees only the rows the submenu's scrolled list has
rendered, so on Windows each row is found through the submenu's "Search models" box, and after
revert a search for each test model must find no Databricks row. The journey opens the picker
with its Ctrl+Shift+E (Command+Shift+E) shortcut from the composer. It then chats on the Claude test model and the GPT test model:
each reply carries a random marker, every gateway request of the turn reaches the model's route
through the request recorder, and the app's `session-state/<id>/events.jsonl` records the turn on
that model with an API call id. Finally `ug revert` runs with the app open, the reopened picker
lists no Databricks row, and no file under the home holds the Databricks bearer (outside
`~/.databrickscfg`) or the GitHub token. Input is the OS accessibility API: on macOS ug's AX client
(`utils/macos_ax.swift`, mouse clicks at element frames) and System Events keys, on Windows ug's UI
Automation client (`utils/windows_uia.ps1`, Invoke or focus) and `SendInput` keys. The app turns
WebView2's UIA provider off, but UIA still reads its buttons and text through MSAA. A failing step
records the accessibility tree; screenshots are taken only before the sign-in is restored, so none
shows the account. Not covered: the GitHub sign-in itself, Linux, a Copilot seat, provider
services, MCP and tracing in the app.
Native Windows global deployment validation (separate test branch):
[run 42948740241](https://github.com/databricks/unity-gateway/actions/runs/42948740241)
passed public configure/reconfigure, standard-user read/execute and write denial,
provisioning-credential rejection, connector/tracing withdrawal, locked-file failure/retry,
and revert with unrelated policy/profile preservation. Live consuming-user OAuth, global
UI inference, and MCP calls/deduplication are not covered by this deployment test.

Windows Desktop MDM component tests also cover fresh setup and managed-to-unmanaged
refresh without workspace configuration, including the feature-disabled response. They
assert discovered Claude models, removal of obsolete managed connectors/tracing/hooks,
retained connectors for unrestricted managed configs, and preserved policy on fetch errors
or explicit Claude exclusion. This additional coverage is not a native Windows UI run.

## Smart Routing savings

This live suite does not assert the on-demand Claude `/smart-router usage` pane. A separate native
TUI recording must establish placement, keyboard navigation and routing-off behavior
after real routed work. See the [component and native coverage](../README.md#smart-routing-savings),
including denied closes followed by price expiry and routing off.
Those component cases include actual and baseline cost totals, session end, routing toggles and unplaced panes.
Denied and unplaced panes identify a panel-opening failure rather than missing usage.
They also verify that a pending pane close cannot delay clear or resume.
The request log's endpoint pricing, sub-cent amounts, history limit and resume/clear
behavior have component coverage. Its current layout still needs the separate native
recording with live model calls. Component checks identify every request row while
bounding the pane height.
Untimed rows cannot crowd out new responses; malformed zero-token history rows
mark the history incomplete without changing valid session totals.
Native component startup checks cover resolved aliases and empty initial request history;
they do not make live model calls.
Codex savings component coverage is described in the
[detailed test index](../README.md#smart-routing-savings).
These component tests use controlled native events. CUJ7 separately requires a
completed native task with a custom main model, hosted children, correlated gateway
responses and a readable usage report; see the [CUJ guide](../e2e_cuj/README.md).
Custom-child billing remains component-only. A passing current-revision native run
and its color recording are required for live savings evidence.
`$smart-router usage` currently has component coverage, including the native tool
request and response through the interposer, completed-turn pricing that excludes
the requesting command, request-history limits and unchanged routing controls.
The empty-session case needs no price cache, updates after completion, and remains
unavailable when child work is pending or usage is incomplete.
A component concurrency regression holds the report pending while on/off commands
complete, including off feedback, and checks that the later report preserves the
updated routing state. Component checks also preserve the footer after a report-only
failure, recover reporting after a failed save, and restore the footer after the
usage turn completes. This does not establish live command responsiveness.
CUJ4 invokes the native Codex skill before and after a live routed task under the default
preset, as described below.
Footer polling tolerates transient Windows read-sharing errors within the existing four-second
deadline; persistent permissions and invalid JSON remain failures. Thread/value checks share one snapshot.
The selected-credential catalog component case controls its clock; the separate
deadline case still verifies lookup suppression after the shared budget expires.

CUJ4 runs the correlated parent/child file-task journey across the named presets and the
managed default for Claude and Codex, and uses `subagent_auto_v0` for both Auto picker
journeys. Under the default preset, Claude first opens an empty usage pane and verifies
that the command makes no inference request.
After the child and parent complete, the Claude journey opens
`/smart-router usage` and requires numeric actual/baseline costs, savings, request
history and the native Usage button, then closes the pane. Request rows must name
the routed models, and the report must show zero savings when routing keeps the main model.
The check accepts a pane beside the conversation and reads its contents independently
so transcript model names cannot satisfy the request-history checks.
Codex invokes `$smart-router usage` before and after the tasks, requiring new native
tool results and a completed answer that reproduces the report. The first report
has no dollar amounts; the second has costs, savings, requests and routed-model usage.
Both agents receive an HTTPS `SMART_ROUTER_USAGE_BASE_URL`; their empty and priced reports
must include its session link. After the task it must match the native session ID and appear
above the requests table. Cowork's session link remains component-tested only.
The command itself is model-mediated and excludes its current turn. Codex still
requires a footer estimate only when routing changed a model.
Offline negative controls reject the old Claude
banner, quoted panes at a prompt, missing routed models, false savings for unchanged
models, incomplete reports and malformed amounts. The journey retains native ANSI
output, screens and model evidence per preset before exit. Live CI
remains required; these assertions do not establish a billing-reconciliation result.

## CUJ2 request matching

CUJ2 greeting and first-prompt routing checks correlate the exact tool-capable task
request before following a successful retry. Session-title traffic repeating the
marker cannot satisfy model/provider checks. The shared matcher has component
coverage in `test_cuj_evidence.py`; a live CUJ run is still required.
Copilot's CUJ2 MPS, CUJ3 catalog and CUJ9 model-source file tasks permit the native Bedrock `thinking.block_binding` compatibility
retry only after the specific validation error, with an otherwise identical payload and a
nonempty HTTP 200. Hidden-file completion, the native model, and existing provider/model
remain asserted. `test_e2e_cuj_helpers.py` covers rejection of unrelated errors, missing or
failed retries, and changes to the model, prompt, tools, effort, output budget or display.
Those cases exercise CUJ9's native task matcher too, including interleaved system/metadata
contexts and rejection of a successful response belonging to another context.

`ug configure` with agent native settings pass-through (`agent_native_config`) currently has
component coverage described in `../README.md`. The live check uses an installed CLI and a real
published configuration on a clean Linux host, without `--global`: inspect the generated Claude
managed settings and both Codex native files, reconfigure after a published edit, and complete real
Claude and Codex turns. This check is not an automated integration-suite case.

Desktop custom-service component checks cover neutral and vendor-containing names in static,
schema and MDM profiles, preserving raw IDs without advertised support. This does not establish
native macOS/Windows picker or inference coverage for custom-service numeric IDs.

Custom Desktop alias ordering coverage includes a static list with a duplicate Claude-named
custom service before and after a different schema first advertises support. Every duplicate
must use the same numeric ID without changing selected models or their order.
Static-list component cases also cover schema-only alias support for a single Claude-named
custom service in user profiles and both MDM outputs, without expanding the allowlist.

## TLS connection recovery

Offline transport checks cover provider-listing GET recovery through the shared retry helper
and independent catalog GET recovery from SSL EOF, including response reads. HTTP rejections,
invalid catalog responses, and other catalog transport errors still fail.
`test_gateway_proxy.py` covers bounded connect retries, unchanged forwarded credentials,
post-send failures, and Gemini keepalives through a failed connection attempt.
`test_mcp_web_search.py` exercises real urllib request framing with controlled socket boundaries:
TLS/refused-connect recovery sends one POST, while write/read EOF, resets, certificate failures,
and HTTP errors never replay it. Proxy selection/bypass and restored response timeouts remain
covered; `test_mcp_web_search_concurrency.py` retains dispatch/cancellation coverage.
These checks do not establish live staging recovery or native MCP proxy retry coverage.

Codex model-service relay component tests reuse the existing subscription relay factory,
including saved-provider and stored-auth model switching. No separate model-service listener
or local session credential is configured. Relay lookup component coverage checks 24-hour
reuse and explicit configure refresh, matching Claude’s saved-result lifetime.
CLI component coverage checks that signed-out list/default launches and configure warn about
manual login and keep workspace authentication. Interactive and exec launches retain the model
list and configured default without invoking browser login. Explicit relay selection retains
native login and stops on login failure/timeout. Signed-out configure component tests exercise
fresh and existing managed settings, then ordinary, explicit-model and exec launches after login
without another configure or privileged authentication write.
Launches leave machine authentication unchanged and point users to explicit configure when
the provider lock prevents relay. Configure prepares settings regardless of login state and
relaxes only unchanged ug-owned selection locks,
retains gateway credentials and native defaults, and keeps the catalog and MCP settings.
Configure/revert checks preserve independent MCP additions and edits across migration and a
subsequent configure, for both new files and pre-existing managed settings.
Logout/re-login does not restore the lock or require sudo during launch. Login/privilege failures,
external policy and incomplete ownership records preserve existing authentication. Browser consent,
live privileged migration and gateway fallback remain separate checks.

Desktop model services now use the same existing subscription relay as direct providers;
no native credential-export support is required. Lifecycle and native-settings/provider-lock
checks are component-level only; schema relay configuration retains unrelated requirements.
Component checks also cover token, discovery and validation failures preserving an installed
Desktop relay and its authentication settings, followed by a successful configure retry.

The macOS Cowork harness records follow-up navigation, composer readiness/focus, input and
command snapshot/Send boundaries in its timing artifact. Component coverage is in
`../test_macos_cowork_harness.py`; timing and reduced Accessibility traversal still require
a native macOS run to establish a speed improvement.

macOS Cowork local-command component cases cover window loss after a validated receipt during
a recorded VM reinstall, both immediately and while waiting for rendered output. Original-task
reopen is bounded to once without command replay; invalid output, inference, unrelated errors
and repeated loss still fail. Native macOS verification is outstanding.

The managed Codex fallback journey checks the generated 200K catalog entry, its cleared
`comp_hash`, a compaction limit within the window, its `medium` reasoning default, and the
native model picker. This suite has no live fallback
compaction-boundary or `comp_hash` model-switch journey; provider overflow for services with
smaller windows and reasoning-effort rejections from non-reasoning backends remain unverified.
See [component coverage](../README.md) for the fallback defaults.

Desktop startup/cleanup follow-up component coverage checks delayed sidebar transitions under
startup deadlines, separate warm-up completion time, snapshot polling before relaunch,
bounded setup-only relaunch without replaying functional work, fail-closed UI retries with
rotated/unreadable/oversized evidence, legitimate missing-log recovery, and correlated
failed-check quarantine handling at finalization. Missing shutdown markers after healthy stops,
passed-check crashes and cleanup/evidence
failures remain fatal. PAT tests cover safe phase diagnostics, the parent timeout budget, and
DNS-only creation retries; quarantine/workflow contracts distinguish unavailable lists from
valid empty lists and bound independent cleanup steps. These Linux component checks do not
establish native macOS recovery or identify the observed PAT timeout's network cause.

Cloud Sandbox timing summaries, shell tunnel stderr, and headless Claude permission-setting
precedence have component regressions in `../test_cloud.py` and
`../test_claude_launch_settings.py`; live Sandbox/native Claude verification is still outstanding.

Router throttle retries and remaining-timeout accounting have component coverage in
`../test_codex_routing.py`; these checks do not establish live gateway retry behavior.

The Codex Desktop command journey records fixed settings-key/equality snapshots
before and after each command/task while retaining its exact final byte comparison.
Adapter metadata distinguishes the public native config read/write/import and
plugin list/install/uninstall method names; request parameters stay private.
These observations identify the point of a settings change without establishing
its writer or exempting any changed setting.


Getter-head focus adds explicit `getter-v1` as another final-window alternative.
Omitted/explicit `key-v1` and explicit `member-v1` retain their entire reports and
serialized bytes, without getter fields or an added getter query pass. Getter mode
selects `runtime_symbol_key_getter_capture` (root/source) and source
`runtime_symbol_key_getter_observations`; the root selection marker declares both
key/member contexts `not_requested`. No earlier final-focus window is read first.
The getter-focus increment changed only the existing static policy literal from
`member-v1` to `getter-v1`; restoring that value recovers the entire prior journey
AST and all bytes outside the two quoted literals. All47 native assertion bodies,
baseline, commands, settings assertions, guards and deadlines remain unchanged.

The accepted bounded public source showed `import("../"+p.u(e)).then(i,...)` and a
local namespace installer. It did not show `p.u` initialization/origin, target
predicate membership, JS filename assembly or association to the earlier target
map. Immutable public Rspack commit
`9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8`,
[`get_chunk_filename.rs` lines456-484](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/get_chunk_filename.rs#L456)
and [`utils.rs` lines167-218](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/utils.rs#L167),
supports runtime-global/export/hoisted variations; actual pinned compiler/options
remain unknown. The proposed direct-assignment spelling is a lexical subset,
not an observed definition or a claim about the pinned generator.

Only getter mode adds one exact `p.u` matching pass within the same globally
unique validated physical/logical key/member co-occurrence entry/current map,
AFTER unchanged key/member-span eligibility, old ambiguity/prior-read and last
free-slot gates. ASCII identifier boundaries exclude near names and an immediate
preceding dot. At most64 following ASCII whitespace bytes are skipped; single
`=` excluding `==`/`=>` is an assignment-HEAD shape, `(` an invocation shape, and
other forms remain other. Full selected-entry coverage/classification and exactly
one assignment head are required before a window. Missing/multiple/incomplete
shapes refuse without selecting first/nearest, expanding scope or falling back.
Comments/strings/shadowing/Unicode can mimic the shape. Bracket/optional-chain,
spaced/escaped identifiers, intervening comments, compound/alias/defineProperty,
exported/hoisted/outside-entry definitions can be omitted. Scoped zero does not
prove resolver absence or that target525659 takes the import branch.

Getter-only metrics distinguish matcher span (`probe_bytes_searched`) from actual
manual byte inspections (`classification_byte_checks`): raw exact-token matches,
including rejected ASCII boundaries, cost work. `raw_token_match_count` equals
`rejected_boundary_count + token_count`; accepted `token_count` sums the five
assignment/invocation/other/boundary-unclassified/spacing-limit categories.
Checks are bounded by68 times RAW matches, never accepted tokens. Span is bounded
by the selected mapped range/shared256MiB; scalar classification uses O(1) state,
no source copy, alias rescan, candidate bag, extra parse/open/map or member I/O.
No hard walltime/heap/RSS promise follows from these work counters.

The single balanced getter-head window uses the SAME total runtime32KiB and
combined16-slot budget, <=16KiB padding/side, entry/map clipping and one strict
UTF-8 decode. Old TWO-stage counters and separate entry-prefix32KiB stay exact.
Unused bytes do not fund a second read; no retry/shift/fallback/reopen occurs.
Later ambiguity discards only this provisional context/identity/span, retaining
spent bytes. Numeric key/member spans may lie outside; containment booleans are
literal bounds only. Status remains unresolved; lexical verification, binding,
mapping and definitions flags remain false. No getter origin/filename/native
readiness or settings-preservation acceptance is established.

The only existing component-test migration is the native caller-contract function
rename from `test_runtime_focus_both_native_callers_explicitly_select_one_member_report`
to `test_runtime_focus_both_native_callers_explicitly_select_one_getter_report` and
its expected policy literal. Every other assertion/body remains unchanged;415
other existing executed cases retain their source. New canonical fixtures cover
lexical/work boundaries, unique-or-refuse selection, old-mode byte equality,
shared-read/slot/alias/global/UTF-8/privacy/resource guards and real I/O forwarding.


Tail focus adds fixed `tail-v1` as another single final-window alternative. The
accepted public getter clips showed exact `p.u=e=>"assets/async/"+e+"."+({`, while
prior accepted member-source facts showed `})[e]+".css",`. Neither established the
complete getter, target map association, JS suffix or filename. `tail-v1` reuses
the existing full-entry unique HEAD probe numerically, without reading a getter
window first. Only after unchanged candidate/key/member-span/old ambiguity/read/
LAST-slot/current-map gates does it verify that exact31B prefix at the HEAD and
add ONE literal `})[e]` matching pass over the ENTIRE suffix after its opener.
All earlier occurrences count; none are skipped to choose a later/nearest hit.

Each raw5B token gets at most7 scalar checks against immediate exact `+".css"`:
full match is known_css_shape, first mismatch OTHER, boundary while still matching
unclassified. Complete inventory/classification and EXACTLY ONE OTHER are required.
Only then test opener_end<=key_span_start and key_span_end<=candidate_start. An
early OTHER plus a later one stays ambiguous; a unique pre-key OTHER refuses.
Ordering is numeric eligibility/provenance only, never map membership. CSS
exclusion is lexical, not proof of a CSS resolver or correct getter closure;
comments/strings/nesting/shadowing and unrelated later lookups can mimic shapes.
Exact CSS-shaped exclusion can itself omit relevant source. Alternate quotes/
whitespace become OTHER; escaped/spaced/other-index/hoisted/static/literal/ternary
forms can be omitted. No body/brace/string/value/filename parser or .js selector.
Cached immutable Rspack9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8 generator references
cited above document variants, not pinned compiler/options or this query's
universality. Source version/options and actual current lookup counts stay unknown
until later approved collection; no query of an actual archive was performed here.

Only this new mode emits `runtime_symbol_key_getter_tail_capture` root/source and
source `runtime_symbol_key_getter_tail_observations`. Root selection marks key,
member and getter contexts not_requested BEFORE the sole funded read. Fixed64
capture fields reuse44 HEAD/base fields without redefining HEAD spans, adding20
prefix/lookup metadata fields. New unperformed match counts/verification/scan and
classification completeness/order are null, known work0; HEAD defaults unchanged.
Root work counts aggregate actual attempts; root candidate/work-range spans stay
null without a surviving unique entry, while source work ranges retain numeric
provenance. No entry identity survives global ambiguity. Captured observations
keep HEAD/key/member/prefix spans numeric with literal containment booleans;
lookup_candidate_in_context must be true. All binding/mapping/definition flags
stay false and status unresolved; no semantic closer or filename claim.

Work is explicit: at most31 prefix byte checks, one suffix matcher span M<=entry
N, and at most7 actual continuation checks per RAW token. Raw=CSS+OTHER+unclassified;
matcher span and manual inspections are separate metrics. Original HEAD checks
remain<=68*HEAD raw. Tail policy matcher spans N+M<=2N, not one traversal; each
pass stays inside the same existing256MiB map. O(1) new counters/spans, no source
copy/candidate bag/alias rescan/new open/map/parse/I/O; no heap/RSS/walltime promise.
A unique5B token gets the SAME balanced32KiB runtime/16 combined slots, <=16KiB
padding/side, entry/map clipping and strict UTF8 once. No fallback/retry/shift/
reopen/second read; unused budget funds nothing else. Old entry-prefix32KiB is
separate. Later ambiguity discards only new provisional/identity/candidate spans,
retains spent work/read and never probes another candidate. All other caps/gates
and old TWO-stage meanings remain unchanged.

Omitted/explicit key-v1, member-v1 AND getter-v1 entire reports/serialized bytes
remain EXACT, with no added prefix/lookup check or field in existing modes. Prior
RPC/module/loader/prefix/broad/member arrays, counts, priorities and coverage stay
exact. Native changes are ONLY the two existing quoted policy VALUES getter-v1
to tail-v1; restoring values recovers whole prior AST/bytes. All47 assertions,
baseline/prompts/sends/commands/settings/guards/deadlines and seven remaining
protected hashes remain exact. The ONLY old test migration renames
`test_runtime_focus_both_native_callers_explicitly_select_one_getter_report` to
`test_runtime_focus_both_native_callers_explicitly_select_one_getter_tail_report`
and changes its expected policy literal, preserving every assertion/body. Other484
executed component cases/source remain unchanged; no485-byte-prefix claim.
New real canonical fixtures cover complete early-hit/CSS/OTHER/order classification,
raw work bounds/partial/UTF8/privacy/aliases/global/shared budgets, one real open/
map/parse and strict refusals. These observations do not establish native acceptance.


`span-v1` adds an explicit ALL-OTHER-span alternative to the final runtime window.
Only this mode enables private `collect_other_span=True` on the existing tail
probe; its default stays False. Same HEAD/prefix/suffix matcher/classifier and
all entry/key-length/ALLmember-length/read/monotonic/slot/map guards remain.
Dedicated O(1) min/max offsets include EVERY already-classified OTHER token in
the existing loop. No new grammar/.js filter/matching pass/data-byte check/source
copy/candidate bag/alias rescan/I/O/parse. Numeric endpoint arithmetic is added
new-mode work bounded by OTHER count; original byte-work metrics keep meaning.

Complete suffix classification precedes any complete span. OTHER0 or unclassified
means no excerpt. Nonempty L=max_end-min_start<=32768 funds ONE context containing
ENTIRE span/all tokens; L>32768 retains exact numeric endpoints/length/fitfalse,
fixed lookup_other_span_limit and read0. No subset/first/nearest/count clamp.
Actual current ALL-OTHER width remains UNKNOWN until future approved collection;
wide metadata-only refusal is legitimate. KnownCSS/OTHER are still lexical,
including comments/strings/nesting/shadowing/omissions; no semantic closer/map/
filename/target predicate/runtime/readiness claim.

Key ordering is INFORMATIONAL ONLY in this version: key_span_before_other_span
records opener_end<=key_start && key_end<=min_OTHER_start. Early/between-key OTHER
stays in fullspan/context if all fit, never filtered. All existing modes preserve
strict behavior. Inherited unique lookup_candidate_span/order keep complete
exact1OTHER+oldorder semantics; OTHER2 leaves them null even on fullspan capture.
A unique pre-key OTHER has oldorderfalse/candidateNULL and may be observed by new
span mode. getter_candidate_span remains HEAD; inherited ambiguous means ENTRY
ownership. New lookup_other_span fields never relabel those legacy fields.

New family runtime_symbol_key_getter_other_span_capture(root/source) and source
observations use context_focus=span-v1. Root marker labels key/member/getter/tail
not_requested BEFORE any funded final read. Fixed70 capture fields reuse64 exact
meanings plus span start/end/bytes/within_limit/key relation/complete. Unperformed
new unknowns null; complete may be true for empty set with null endpoints. Source
observation has actual OTHER count/all-span bounds/fullspan containment; legacy
unique-candidate containment is null when absent, HEAD/key/member booleans literal.
Status unresolved and lexical/binding/mapping/definitions flags remain false.

SAME total runtime32KiB/16 combined slots/<=16KiB padding/side/old-prefix separate
32KiB. Balanced padding around fullspan, entry/map clipping retaining all tokens,
strict UTF8 once, no rebalance/shift/retry/fallback/secondread/reopen. Later global
entry ambiguity discards only new provisional/identity/unique+all-span/order
endpoints, retains actual work/read and never probes another entry. No cap raise,
heap/RSS/walltime guarantee or semantic filtering. HEAD+suffix matcher spans<=2N,
manual checks remain HEAD<=68*raw/prefix<=31/CSS<=7*raw, numeric updates separate.

ENTIRE omitted/explicitkey/member/getter/tail reports AND serialized bytes remain
EXACT; no span fields/aggregation/query in old modes. Prior RPC/module/loader/
prefix/broad/member arrays, counts/priority/coverage/TWOstage counters unchanged.
Native edits ONLY two existing quoted policy VALUES tail-v1->span-v1 (same7chars,
no formatting). Restore values =>whole prior AST/bytes, all47 native assertion
bodies/outsidevalue bytes/baseline/prompts/commands/settings/guards/deadlines exact;
remaining7 protected hashes exact. ONE old caller-contract test rename from
...one_getter_tail_report to ...one_getter_span_report plus expected literal ONLY,
all assertions/body retained; other567 current executed cases/source exact.
No568-byte-prefix claim. New canonical multi/early/32767-32768-32769/UTF8/budget/
global/privacy/caps/noextraIO cases plus entire existing-selection compatibility
verify observation policy; no native acceptance claim follows.


`pair-v1` explicitly changes resource accounting: at most16 serialized RECORDS
per source, but up to17 physical context SEGMENTS on the sole pair source.
A single structured entry group consumes1 record slot and contains2 excerpts;
this is NOT the unchanged16-excerpt contract. Current15prior(14RPC+1module)+pair
is16records/17segments. Globally at most1pair; unchanged16sources imply worst-case
256records/257segments, not256segments. Old modes retain their original caps and
entire reports/bytes. Native static policy now changes only span-v1->pair-v1.

The final focus intentionally allows TWO distinct funded read/decode attempts,
<=16384B EACH and actual sum<=32768B, not one window and not retry/fallback.
Only pair-v1 has new family runtime_symbol_key_getter_other_pair_capture(root/
source) and source observations. Explicit mode marker declares earlier focuses
not_requested plus segment/attempt limits and pair_entry_group_exception_v1.
Fixed88capture fields=70 preserved meanings+18pair/accounting fields; fixed2
numeric work rows have no payload. captured_count counts GROUPS(0/1), while
pair_captured_segment_count is0/2; attempts/decodes/actualbytes and exported
records-vs-segments are separate. Root sums actual source counts, never treats
per-source17 as a global limit. No hidden two-context grouping.

Same unique validated entry/currentmap and old key+ALLmember LENGTH/read0/
monotonic/LASTrecordslot/index guards and priorities. Reuse current HEAD/prefix/
suffix classifier/minmax; require EXACT2OTHER, complete classification and
fullspan>32768. Other counts or a narrow span refuse; no subset/firstnearest or
span-mode fallback. Two5B token intervals derive NUMERICALLY from extrema; they
have no semantic role. Each gets independent balanced16KiB context (8189before,
8190after5Btoken), entry/map clipped, no rebalance/borrowing/shift. Both windows
must be disjoint and include complete tokens; gap is NOT context-covered. No
new grammar/.js filter/matcher/data-byte check/IO/parse/alias rescan/body/filename
parser or execution. Legacy70 meanings retain wide fullspan fitFALSE, unique
spans/orderNULL, HEAD unchanged and inherited ambiguous ENTRY ownership only.
Key ordering remains informational; all flags unresolved/unverified/false.

StrictUTF8 once per segment. Counters increment BEFORE each attempt. Failfirst
means no second payload read; failsecond discards first decoded text and entire
group. Neither exports a partial context/entry identity; actual bytes/attempts/
decodes retained. Only both success commits1group/2segments. Later global entry
ambiguity clears ONLY new group/identity/spans, retains work/read and never
reads another pair or reopens an earlier map. Unused bytes do not fund retries
or another focus. Shared runtime32KiB/old TWOstage meanings/old-prefix separate
32KiB stay exact; two fixed buffers/metadata change object cardinality, no hard
heap/RSS/walltime claim.

ENTIRE omitted/explicitkey/member/getter/tail/span reports AND serialized bytes
remain exact, no pair fields/planning/work in old modes. Native edits ONLY the
two existing quoted span-v1->pair-v1 VALUES (both7chars/no formatting); reverting
values recovers whole old AST/bytes/all47 native assertions/outsidevalues and
remaining7protected hashes. One caller-contract ...one_getter_span_report to
...one_getter_pair_report rename and expected literal only; all assertions/body
retained, other635 current cases/source exact, no636-byte-prefix claim. Existing
protected reader/workflow/assertion changes outside7 remain scope blockers.

New canonical cases cover explicit16records/17segments, both funded attempts,
first/second UTF8 failures/all-or-nothing export, per-segment clips/gap/count/wide
requirements, budgets/global/refusal/privacy/realmap caps/noextraIO. They do not
establish semantic closers, target map/filename/runtime/branch/readiness or native
acceptance. Actual client pair source remains unobserved until later approval.


### Current inline-table lexical observation (`map-v1`)

The native packaged-plugin observer explicitly selects `map-v1`. This mode adds
new parsing and mapped-source inspection work: after the existing complete HEAD
and suffix inventories, an exact `+".js"` continuation is counted as a separate
subset of the original OTHER matches. The complete subset must contain exactly
one occurrence before any key-order test. The original 70 fields retain their
OTHER counts, full-span limits, exact-one nulls and entry-ambiguity meanings.

A new finite lexer validates the entire interval between the verified inline
prefix and that unique JS-shaped tail. Its supported subset contains numeric or
plain quoted ASCII data keys and plain quoted ASCII string values, separated by
colons, commas, optional trailing comma and ASCII whitespace. It refuses comments,
nested values, expressions, escapes, Unicode, computed/spread/method keys and
`__proto__`. The new work is capped at 256 KiB, with one cached source-byte load
per visited byte and at most `64 * (loaded + 1)` manual byte checks. Additional
JS-continuation checks are separate and bounded by six times the existing raw
lookup count. This is additional lexical parsing, not an unchanged single pass.

Quoted key bodies are limited to 64 bytes, value bodies to 128, and maximal
whitespace runs to 64. Numeric tokens are limited to 32 bytes and decimal
exponents to two digits with absolute value at most 32, before arithmetic.
Exact bounded rational normalization accepts only nonnegative integer values
through `2^53 - 1`; no float, JavaScript or general number-to-string evaluator is
used. Equivalent numeric target keys, including `5.25659e5` and `525659.0`, count
as duplicate target properties and refuse the proof. Quoted `"525659"` matches;
quoted `"0525659"` and `"5.25659e5"` remain distinct string keys. Unsupported or
precision-sensitive forms refuse the entire validation. Every value byte is
consumed; target-looking text inside values cannot establish a property.

Only complete supported validation with exactly one semantic target property,
whose raw key span equals the existing key span including quotes, permits one
fresh key-focused context. The whole raw value token must fit that context; the
lexer emits no parsed value and never reuses a historical value. This mode uses
the existing single read site: at most one funded strict UTF-8 attempt and 32 KiB,
16 records and 16 physical excerpts per source, 256 per report. The pair-only
17-excerpt exception and two-read policy remain exclusive to `pair-v1`. Earlier
observations keep their priority, and the old entry-prefix budget stays separate.

The fixed root/source capture has 107 fields, including nine fixed lexer limits.
The new marker and family describe only a local literal association. The outer
comment/string state, JavaScript scope, getter identity, runtime binding, mapping,
filename and native readiness remain unresolved; all legacy binding flags stay
false. Partial scans and unsupported syntax are scoped refusals, not absence or
invalid-client claims. Later global ambiguity discards only the new context and
provenance while retaining actual work and read counts.

Reference: immutable Rspack `9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8`,
`utils.rs` 167–268, `get_chunk_filename.rs` 371–401 and 460–485, and
`module_chunk_loading_with_loading.ejs`. These sources support chunk-ID map and
loader patterns but currently hoist multi-entry maps. The actual pinned compiler,
options and mode are unknown; observed inline syntax grounds this narrow subset,
not a universal format claim. Synthetic canonical component coverage validates
this policy; no native acceptance is established. Entire reports and serialized
bytes for omitted/explicit `key-v1`, `member-v1`, `getter-v1`, `tail-v1`, `span-v1`
and `pair-v1` must remain exact, with no new lexer work in those modes.


### Conditional candidate entry prefix (`file-v1`)

The native observer explicitly selects `file-v1`. It reuses the complete local
HEAD/prefix/JS-subset/table proof, then derives a conditional candidate from the
fresh value token. Only nonempty lowercase ASCII hex through 128 bytes is
supported. Owner paths must pass a bounded ASCII segment check. The accepted
`../` import literal and the ASAR-relative directory model remain explicit
conditional premises: the current import site, runtime URL namespace, outer
JavaScript scope, getter identity, binding and readiness are not established.
No opaque value or application hash is hardcoded; unsupported forms refuse.

This mode adds mapped-value inspection, bounded string construction and two
metadata lookup passes. Before constructing a candidate or entering either new
entry lookup loop, it obtains `J = len(validated_packed_js_entries)` without a
counting pass and computes prospective ASCII path length `P`. Existing limits
`J <= 262144` and `P <= 4096` remain. The report-wide comparison-work reservation
is `W = J * (P + 2)`, capped at 8,388,608 abstract units. It bounds full path
comparison work plus both endpoint comparisons per entry. These units are not
CPU instructions, wall time, RSS, memory bytes or source-byte checks. An unfunded
preflight constructs no path, visits no metadata entries and reads no context;
already spent proof, value and owner checks remain reported.

A funded preflight reserves all `W` before concatenation and never refunds it,
even when the candidate is missing or later ambiguous. Prospective inputs,
reservations and actual visits/comparisons have separate counters. Root remaining
budget is mirrored into source captures without duplicating source reservations.
The first complete pass requires one exact full path; the second requires one
logical packed-JS owner of its physical range. Aliases, missing/excluded entries,
empty entries or any target range outside the existing mapped prefix refuse.
There is no directory listing, extra open/map/ASAR parse, target import or fallback.

Only then does the original shared read site fund one contiguous candidate-entry
prefix through 32 KiB, clipped to that entry. It uses one strict UTF-8 attempt,
16 records and 16 physical contexts per source, 256 per report. There is no earlier
key window, retry, second focus, redistribution or reopening. The pair-only
17-context exception stays exclusive to `pair-v1`; the entry-prefix budget and
old two-stage runtime counter keep their meanings. Later global ambiguity removes
only the new context and provenance while retaining spent work and reservations.

The new root/source capture has 155 fields, including 11 candidate limits. A file
observation has 59 metadata fields plus its context. It uses `table_owner_entry`
and `candidate_entry`, with explicit context/provenance roles; key, HEAD and table
coordinates always describe the owner. Literal containment and candidate-prefix
truncation are reported honestly. All legacy binding flags stay false and status
unresolved: this observes a lexical conditional candidate, not actual mapping,
filename execution, target-branch selection or native acceptance.

Reference: cached immutable Rspack `9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8`,
`get_chunk_filename.rs` 371–401 and 460–485, `utils.rs` 167–218, and
`module_chunk_loading_with_loading.ejs`. The reference currently hoists maps and
supports other forms; the pinned compiler/options are unknown. The supported
subset is grounded in the accepted literal shapes and refuses other syntax.
Synthetic canonical coverage validates the new resource and observation contract.
Entire reports and serialized bytes for omitted/explicit `key-v1`, `member-v1`,
`getter-v1`, `tail-v1`, `span-v1`, `pair-v1` and `map-v1` remain exact, with no new
file-stage work or fields in those modes.


### Same-fd candidate range (`read-v1`)

The native observer explicitly selects `read-v1`. This mode adds one non-prefix
source-I/O region on the same already-open archive descriptor. The original
256 MiB prefix mapping, discovery, parsing and linear scan limits stay unchanged.
The candidate must lie wholly outside that source's mapped prefix and its entire
nonempty range must fit the opened raw file. Mapped and straddling candidates
refuse; `file-v1` retains its original out-of-prefix refusal.

The complete owner HEAD/prefix/suffix/unique-JS-shape/flat-table proof, fresh
lowercase-hex value validation, exact conditional path and all range owners remain
required. The report-wide `W = J * (P + 2)` comparison reservation still precedes
construction/lookup and never refunds. Current import base, archive URL namespace,
outer scope, getter identity and runtime binding remain conditional and unproved.
No application hash, opaque value, path, offset or size is hardcoded.

The new context pipeline reserves `N = min(candidate_size, 32768)` and latches one
attempt before added descriptor calls. Initial/opened and before/after same-fd
snapshots use distinct time roles. Initial path/opened identity compares device,
inode, size and nanosecond mtime, then common integer `st_birthtime_ns` when both
have it, or ctime only when both lack birthtime. Mixed availability, nonintegers
and booleans refuse. Both same-fd pre/post checks retain device, inode, size,
mtime and metadata ctime against the opened fd baseline. Added maxima remain two
`fstat` calls, one seek, one `os.read`, and one strict UTF-8 decode. Compatible
checks count five actual field equalities each, at most 15, plus three regular
checks; incomparable initial time fields count four equalities and one regular
check. Two optional-field attribute queries and fixed presence/type checks are
separate scalar work, not paired-field comparisons, source bytes or CPU metrics. No descriptor, host path, device/inode or time values
are serialized. Endpoint checks do not establish atomic immutable content.

Post-stat runs after every returned buffer, including short reads and EOF; stat
failure or source change takes precedence over short-read refusal. Only an exact
read and matching post-snapshot permit decoding. Errors, short/invalid UTF-8 and
later global ambiguity export no partial text or new provenance. Spent bytes,
call counts and full `N`/`W` reservations remain; there is no retry, reopening,
second focus, cursor restoration, earlier key window or budget redistribution.
The new branch returns before the unchanged old mapped read site.

Prefix `bytes_scanned`, additional API-requested bytes, returned bytes and decoder
input are distinct. Returned bytes are charged even when discarded. Decoder
examination has only a submitted-byte upper bound; internal checks are unmeasured.
Call counts describe Python API invocations, not exact kernel calls, physical I/O,
CPU or RSS. Allocation adds one bounded bytes object and its decoded string.
The original shared 32 KiB runtime limit and last free record still apply:
16 records and 16 physical contexts per source, 256 per report. The pair-only
17-context exception remains exclusive to `pair-v1`.

The new capture has 187 fields, including 14 range limits, 11 candidate limits and
nine lexer limits. An observation has 91 metadata fields plus its single context;
the explicit selection marker has 31 fields. The snapshot-kind value is
`initial_common_birthtime_else_ctime_fd_ctime_v2`; the schema keys and limits are
unchanged. `candidate_full_range_mapped` stays
false on successful outside-prefix reads; separate raw-fit/snapshot flags describe
eligibility. Owner key, HEAD, table and member coordinates retain their roles;
containment against the candidate window is literal. All legacy binding flags
stay false and status unresolved. No target branch, live filename, mapping,
readiness or native acceptance follows from this diagnostic.

Synthetic coverage uses real archives, maps, descriptors and primary observers,
with labeled fault injection only at the OS boundary. Cases cover full-cap sparse
and small partial maps, identity changes, short/EOF/errors, UTF-8, guards, aliases,
reservations, record priority, later ambiguity and privacy. New parameter IDs are
short semantic ASCII names; all component IDs plus pytest stage suffixes must
stay below Windows's 32,767-character environment-value limit. The three earlier
UTF-8 test IDs, payloads and assertions remain exact. Entire reports and serialized
bytes for all nine previous invocations, including omitted/explicit `key-v1`
through `file-v1`, remain unchanged with no new old-mode I/O or query work.
