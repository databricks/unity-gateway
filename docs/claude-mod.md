# Claude mod entry point

UG's Claude launcher loads `hooks/register.ts` through the existing launch-scoped
`ug-smart-router` plugin in sessions launched with smart routing. Claude Code 2.1.290 or
newer is required.

Managed routing and `--enable-smart-routing` default to
`subagent_orch_v0_blind_subagent_model`, with Auto and savings off.
Select `subagent_auto_savings_v0` explicitly for Auto with savings. `subagent_auto_v0` enables Auto without savings. The older
`subagent_auto_v0_claude_only` version remains supported for Claude.
The launcher derives its internal Auto flag and supplies the picker only for these Auto versions.
An inherited Auto flag, managed routing, or a saved Auto row cannot enable the feature.

The existing `_write_routed_claude_plugin()` copies the packaged TypeScript entry point
from `src/ucode/agents/claude_mods/` and writes `hooks/hooks.json` into that plugin.
Every routed launch includes the status band above the prompt. It shows at launch and after
each `/smart-router on|off`, and hides once the next prompt's turn completes. The prompt hint row (the line under the
input with the permission mode) carries `smart router ON` or `smart router OFF`, or
`smart router ERROR (/smart-router logs for details)` once the startup check turns routing off
until the next `/smart-router on|off`, followed by
` · N subagents running` while Claude's native agent list has running agents (singular for one).
A failed startup check (any failure except HTTP 404) shows the same OFF band and ERROR hint, with the
trailer `⚠ Smart Router couldn't validate this session's model list`. `/smart-router logs` lists it as
`Failed to validate smart routing. Press enter for details.`, and its detail gives the reason.
`/smart-router on` runs the same check first. An unsupported list or a failed check leaves routing off with the same warning and logs row.
Under Auto it starts with `Auto (<main model>)`; with the static catalog row, that names the main
model the mod holds, not the row's default-variant alias, and updates on each switch. It is the
prompt hint for the main model. Native displays `Auto mode: Subagents smart routed.`
when the user selects Auto. Saving a main model updates the prompt hint silently.
The Auto main-model chooser opens only after the person confirms Auto in `/model` and the
picker closes, or on `/model auto`. Use the arrow keys to scroll through the available main models.
Use native `/effort` to change effort.
The count also includes background agents after the parent turn ends and refreshes within
one second; unchanged counts do not trigger redraws. Both full and subagent-only smart
routing launches use this path, and the existing temporary-directory lifecycle
cleans up the files when Claude exits.

The same entry point routes Agent/Task calls in a native `tool.call` hook. It pipes the
call as JSON to `ug claude-router-hook route-subagent-mod`, whose argument list arrives in
the `routeCommand` plugin option, and continues with the original input. The matching
`agent.spawn` hook applies the selected model, preserving the agent's type, prompt,
name and permissions. The routing response contains only `model` and `rationale`;
the model retains Claude's `[1m]` context hint for eligible GPT models.
New native launches offer task roles without generated model-specific agent types.
Smart Router chooses the execution model independently of the requested role or name.

Claude may review an Agent call server-side before a mod sees its streamed response. When
Claude's local auto-mode fallback check is on — the default, with
`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `DISABLE_TELEMETRY` and `DO_NOT_TRACK` unset —
a native `turn.step` hook holds a reply that contains Agent calls until the router has
answered for each one, then replaces only that `description` with
`<animal> · <model> · <task>` before the call is recorded, so the collapsed parallel-agent
header and the task list show the routed label. The rewrite voids the server-side verdict,
so the local fallback check re-approves the rewritten call; that is one extra local
auto-mode check per routed launch. When the fallback check is off — any of those variables
set, with Claude's own read: any non-empty value for the first two, 1/true/yes/on for
`DO_NOT_TRACK` — or `CLAUDE_CODE_AUTO_MODE_SERVER=1` keeps the server's verdict, the stream
passes through untouched and routing happens at `tool.call` instead, never changing an input
auto mode has reviewed. The selected model is applied at `agent.spawn` on both paths, and
parallel calls route as the host dispatches them. The spawn sets the task's description to
the routed label — spawn runs after the permission decision, so the reviewed call is never
mutated — which is what tasks, `/tasks` and completion notices show as, in every mode
including when nonessential traffic is off. Only the collapsed parallel-agent header and the
parent transcript show the model's own description when the stream rewrite is skipped.
A model-written description can name the model the parent asked for even though routing
overrode it, so no other mod surface prints it: routing cards and rows quote the neutral
title, a lone tool row displays the label through `ui.render`, and the completed-task
notice's heading quotes the routed label at render time — matching either the written
description or the spawn label — while its summary stays as written.
The task title comes from the first sentence of the prompt.
The selected model is a prediction until the child starts. Routing cards, the agent list and
completed-task notices use the spawn receipt and flag a mismatch with `⚠ selected <model>`.
Known gap: Anthropic can turn the fallback check off server-side (the
`tengu_bright_dragonfly` flag) with no environment variable, and the mod cannot detect that;
those sessions still take the rewrite path and would see auto mode block the rewritten call.
A host that reports no launch model is logged and its labels are not saved. Session-scoped
display files keep the receipts across resume. Native task descriptions, full prompts, agent
addresses and permissions are unchanged.
In subagent-only mode, the native tool description explains that a requested model
outside the built-in choices does not prevent a general-purpose launch; the router
selects an available execution model.
After a successful spawn, the Agent/Task result carries model-visible context with the
child ID, router-selected model, and model reported by Claude's spawn result. The parent
reply delivers each recorded completion once from that request's owned children, without parsing
model-written references. Model identity and running status stay in the native routing
UI; assistant replies do not duplicate successful lifecycle updates. Interrupted or
failed children still produce an explicit report. Spawn-step prose is buffered and suppressed before
streaming or transcript storage. Missing host model
information remains explicitly unknown. Denials and tool errors retain their original
results without a success annotation. If Claude reports a different model than the route,
the routing row also shows `Launched Model` separately. This is host launch metadata,
not verification of the provider's underlying model version. Usage telemetry may name a
provider backend; it does not replace the confirmed launch identity in reports.
Forks keep their native model; resumed routed children keep the router-selected model. Both
keep auto mode's verdict usable: forks skip the rewrite, and routed children re-earn the local
fallback check's approval on the rewrite path.
The display label uses a random animal from a list of 100, without repeats until the list
is exhausted; later cycles append `2`, `3`, and so on. Each call keeps its name while
the plugin is loaded. Animal names are display labels for routing rows, parallel
decision cards and the bottom panel. Claude's messages retain the agent's native name
or type; routing does not inject a name into the reviewed call.
The native bottom subagent panel uses Claude's `subagentStatusLine` extension, outside
`ui.render`. After a routed spawn succeeds, the mod saves its animal name against the
returned child ID in the temporary plugin directory, with the session ID. The plugin's
default status-line command reads that mapping and displays the same animal, current
task label, token count, and running elapsed time. Claude retains the row controls and
refreshes the custom text on its own status-line cadence. Unmapped tasks, stale-session
records, and unreadable records retain native rendering; a failed write never prevents
the agent from starting. User-configured status lines keep Claude's normal precedence.
The mapping is removed with the launch directory, not written to user settings.
The matching Agent row shows a spinner and elapsed seconds while the router answers. Claude
hides that row once a second Agent call joins it, so while any call is routing, the turn's
spinner line also reads `Selecting a model… Ns` or `Selecting models for N agents… Ns`,
timed from the oldest waiting call; Claude's own glyph and counters stay.
A lone call's decision is drawn under its Agent row: `↳ Selected Model:` in green with its
routing time, then the indented `Reason:`. Claude folds parallel Agent rows into its own
"Running N agents" block, which raises no render hook, so calls that were routing at the same
time are drawn instead as cards (bold task, selected model, rationale) above the parent's
next reply, in call order. A reply is claimed by its message id on its first block drawn after
routing; the message that issued the calls is drawn before routing finishes and is never used,
a call still routing waits for a later reply, and a call whose routing failed draws no card.
Cards survive a turn that ends while the reply waits on a background agent and are dropped
only when the turn is aborted. Nothing is drawn above the prompt and nothing is logged.
Decisions are kept for the session; a plugin reload clears them from the screen. The
`/smart-router logs` pane opens a recorded decision and shows its validated explanation
and offered-model comparisons when task-text logging permits those details to be saved.
`ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI=0` hides these selections, reasons,
timers and parallel cards. The in-progress "Selecting a model…" spinner line and the
turn spinner still say routing is under way; they name no model. The flag preserves
native rows, animal names and routing behavior.
Claude Auto's and the blind orch v0 config versions set it to `0`; other mappings set it
to `1`.
Without a version selector, an unset flag preserves the visible routing details.
The same flag suppresses Codex's routed-subagent model card and post-launch model
verification message, without changing the model injected into the spawn request.

Disabled routing, command failures, and invalid responses keep the original call;
failures also log a diagnostic.

### Routing explanations

`/smart-router logs` uses the existing logs pane. Select a recorded decision to see its
validated explanation and compare the models the router was offered. **Show numbers**
reveals optional quality, cost, and scoring estimates; these are not measured outcomes
or billed costs. Missing or invalid explanation data leaves the selected route and its
original rationale visible.

Detailed comparisons require the routing service to include optional explanation data
as `route_selection[0].params.routing_explanation`, either a JSON-encoded string or
an object. The decoded object is limited to 64 KiB and must contain finite JSON values.
Older services remain compatible: the log detail shows the original rationale and notes
that no detailed explanation was recorded, while routing continues normally. Malformed,
oversized, or mismatched explanation data is discarded independently of the model
selection. Opening a detail uses the saved decision and never reruns the router.

The explanation object contains `selected_model`, `summary`, `task_understanding`
(a list of short strings), and `models`. Each model entry contains `id`, `name`,
`selected`, `considered`, and `reason`; exactly one selected entry must match the routed
model. Model IDs remove any synthetic Anthropic gateway wrapper. For `system.ai.` IDs,
the client also removes that prefix and a trailing `[1m]` context hint. Other IDs with
at least three dot-separated parts retain their full offered name, including `[1m]` when
present; shorter IDs drop that suffix. The client requires one explanation row per distinct
offered model and rejects missing, repeated, or extra rows. Optional `quality_estimate`, `estimated_cost_usd`, `routing_score`, `components`,
and `difference_from_winner` supply the numeric view. An optional `formula`
explains the scoring policy. Any supplied `session_id` or `tool_use_id`, including
inside `evidence`, must match the recorded call. Claude's session log retains its
existing bounded prompt preview, task digest and length. The service must describe the same
decision and offered alternatives, including reasons for excluded models, without
running another classifier or changing its selection policy.

In eligible Smart Router Orchestrator launches, `tool.describe` replaces the native
Agent/Task delegation advice with the orchestrator's instructions. It changes only the
description, preserving the native input schema and execution. The host's `Usage notes`
section stays intact for native continuation mechanics; when the host description has
no such section, the mod keeps a fixed note on resuming an agent through SendMessage,
with the host's `fork` exception when the host offers fork subagents.
The orchestrator instructions explicitly tell the parent to end its current turn when only background work remains
and wait for the completion notification, without launching another worker to wait.
The notification must arrive from the host; the parent must not invent a completion
or predict the result. A waiting status hands control back to the host without
ending the assignment.
Other native ownership and task-selection advice is replaced. The description reads the
same saved session overrides as routing. Before each model request, a changed
orchestration state invalidates Claude's description cache, including changes made by
the CLI/skill fallback: off restores native advice, and on restores the launch's
orchestrator advice. Eligible launches also pass `--system-prompt-snapshot off`:
Claude's saved prompt snapshots otherwise override refreshed tool descriptions after
a successful request or resume. This disables native prompt-snapshot recording and
reuse for those launches; conversation persistence and API prompt caching stay enabled.
Routing-only and ineligible launches keep Claude's default snapshot behavior and
native advice. The activation context
puts the skill location and loading instruction before the delegation guidance so
Claude can recover the full workflow when its hook output is truncated.

The old routing PreToolUse hook is no longer written, so a call is not routed twice. A
`route-subagent` hook that an earlier UG version persisted still gets its PreToolUse
response and plain-text notice.

Routed launches install two managed settings hooks alongside that mod under the same
`claude-router-hook` marker: a `PreToolUse` hold for `TaskOutput|BashOutput|Read|Bash`
and a matching `PostToolUse` recorder that runs in the background (`async: true`), so
only the hold hook can add latency. Inside a subagent, a poll of a *running* background
task — a task-id poll, a read of the session's background-task output file `…/<session>/tasks/<id>.output`, or a Bash
command built only from sleeps and `cat`/`tail`/`head`/`wc` of that path — is held in
the hook process until the task exits, the file changes past `min_hold` (60 s), or a
540 s ceiling, and then continues with its input unchanged. The first poll of a task is
never held, a finished task's output passes at once even past the backstop below, and
the poll key carries the read window or command, so paging through a running task's
output is never held — only re-reading the same slice is. The recorder counts
consecutive byte-identical poll results (timestamps and durations stripped) and total
poll turns per subagent; after 20 identical results or 300 poll turns the next poll of
a running task is denied with a reason pointing at the completion notification. A
task-id poll whose output file cannot be resolved is never denied, since its status is
unknown. Both hooks fail open on any error, unknown shape, or root-session call; a session
that turns smart routing off through its controls, or whose controls become unreadable,
stops holding immediately; and the hold ceiling
stays below the hold hook's 600 s timeout, so a stalled hook can never gate a tool call.

`constants.ts` holds the values the mod shares with UG's CLI and the gateway: the recipe
body field, the disabled recipe, the CLI module, agent, and routing flags, and the
routing keys used to read session overrides. It ships
beside the entry point and stays out of `hooks.json`, which lists only `register.ts` as a
module. Claude's
capability scanner requires a literal name at each `$.env.get`/`$.env.set` call site so it
can list what the module reads and writes, and `plugin validate` rejects a variable in that
position: "$.env.get takes a literal name as its first argument". Keep those names inline.

The mod merges the launch recipe into `CLAUDE_CODE_EXTRA_BODY` as
`smart_router_recipe_name` and intercepts the existing skill's `/smart-router on|off` command locally, without inference or command
registration. Off sets every routing flag to `0` and the recipe to `DISABLED`; on
restores the original flags and recipe, including originally absent variables.
Other request-body fields are preserved. The mod leaves `ANTHROPIC_CUSTOM_HEADERS`
untouched, and UG no longer adds a recipe header to Claude's settings.
Recipe line breaks and extra bodies that are not JSON objects are rejected.
A failed write attempts to restore prior values and reports failure; the native environment API does not provide an atomic transaction.

The launch and explicit toggles replace any existing `smart_router_recipe_name` body field.
The gateway must support body-recipe parsing.

The baseline comes from native plugin options and survives `/clear`, `/compact`, and
plugin reloads. Toggles affect future requests and newly spawned hooks; already running
child processes retain their inherited environment. No toggle writes settings or snapshots.

An explicit `/smart-router on|off` also asks UG's CLI to replace the session controls that
routing hooks apply over the environment, so an "off" saved earlier by the CLI or the skill
cannot outlast the command. The mod writes no file itself: it runs the existing
`--enable-smart-routing`/`--disable-smart-routing` entry point, which validates and replaces
that file atomically. Session start restores only the launch baseline, so an override saved
before `/clear` still survives it. The live skill-toggle journey covers the real CLI write;
native component tests stub the process calls.

Set `SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING=1` before launch to skip the
feedback requirement for `/smart-router off` and leaving Auto through `/model`.
It defaults to `0`; unset and all values other than exactly `1` preserve the flow
below. This does not disable manual `/isaac-feedback` submissions or change
Omnigent's separate Codex CLI menu-state guard.

Before each on-to-off change, Isaac sessions with
`ISAAC_SMART_ROUTER_FEEDBACK=1` or `true` require a reason of at least 16 characters after
trimming surrounding whitespace. Isaac sets this flag from its
rollout setting or the user's explicit `1`/`0` or `true`/`false` override. As with UG's other
boolean environment flags, `1`, `true`, `yes`, and `on` enable it (case-insensitive,
with surrounding whitespace ignored); other values disable it. It controls Isaac feedback
availability, so UG's routing presets and on/off toggles leave it unchanged.
The native form keeps routing on until Enter accepts a valid reason. It closes the
form and shows the sending message and feedback ID before starting Isaac. The existing
native background callback runs `isaac feedback --with-evidence` to capture and upload
the report while the user continues working. Routing is turned off independently of
that process. Delivery produces both a persistent message and a success toast;
a failed upload offers `/isaac-feedback retry <id>` when a local snapshot was saved.
Before submitting, Cancel or Escape leaves routing on and sends nothing. A missing
`isaac` executable at launch or an unavailable form leaves routing on. A feedback submission failure after a valid
reason leaves routing off and reports the failure in the transcript. The form makes no model requests.

After the form turns routing off, the mod logs `Smart Router is off` to the transcript, the
reply an off without the form gives.

To turn routing off after collecting the reason somewhere other than the mod's form, first
have Isaac save that feedback, then send `/smart-router off --feedback-collected`. The mod
skips its form and turns routing off right away. A plain `/smart-router off` still opens the
form. `--feedback-collected` works only after `off` and does nothing when the feedback rule
is off.

Today `--feedback-collected` is honored only when `ISAAC_LAUNCH_MODE=omni`, where Omnigent's
Web UI is the caller. Those sessions also skip the CLI's reason rule. To support a caller in
another launch mode, widen both checks: the one in `isaac-feedback.ts` and the one in
`_toggle_current_smart_routing_session` in `cli.py`.

The Codex CLI takes the same flag. With `ISAAC_LAUNCH_MODE=omni`,
`ucode.cli codex --disable-smart-routing` keeps routing on unless the flag is passed, whether
or not the feedback rule is on.

In sessions with `ISAAC_SMART_ROUTER_FEEDBACK` enabled, `/isaac-feedback` uses the same native
form, capture, and background uploader as `/smart-router off`. It remains available
after routing is turned off so users can report on an earlier routed task. It asks
for a category when none was supplied, and for feedback text when the invocation is empty.
`/isaac-feedback --category smart-routing <text>` submits directly. Smart-routing
reports pin the current session's most recent task by its native user-message ID.
The `session.append` hook remembers that ID; a session with no observed prompt uses
Isaac's existing target inspection before opening the form. Empty sessions use an
unmatched `no-prior-task` selector so subsequent work cannot become their target.
The native flow does not generate an agent note. Other reports retain their text-only
transport and do not receive an evidence feedback ID. `/isaac-feedback retry <id>` uploads the saved
snapshot in the background without capturing it again.

The submission and its sending/completion messages make no model requests and
need no updated Isaac skill instructions. Explicit inspection and local-preview
requests still use the existing skill. Earlier targets, agent notes, and additional
files remain available through the existing Isaac CLI options.

Claude sessions launched without smart routing use the existing feedback skill.

Each submission passes Claude's native session ID and the current routing controls
to Isaac. Valid session-file overrides are copied into that child process's environment,
so turning routing off or back on cannot change the report's recorded settings.
These settings describe submission time; subagent execution still requires routing-log
evidence. An invalid controls file remains unverified.

These uploads belong to the running Claude session. Keep it open until completion;
if interrupted, retry the saved evidence ID on the same machine. If capture did not
finish, submit the feedback again. No Isaac background worker or new CLI options are
required. Evidence is collected in the background: the selected task stays fixed,
while transcript and file snapshots reflect capture time and available file history.

`isaac-feedback.ts` owns this Databricks-specific policy, form, and submission.
`register.ts` binds the routing callbacks before Isaac's command guard, then
handles toggles the guard passes through. Claude's mod compiler requires engine
API calls to stay in the file that receives `$`.
`routing-state.ts` supplies the shared enabled check; launch options, live
environment values, and resolved session overrides use the same check on their
respective values.

The CLI/skill path, including Codex, enforces the same minimum through the session
toggle's `--smart-router-feedback` argument. The skill asks for the reason before
retrying the toggle and submits it through `/isaac-feedback` on success. The CLI
validates the reason; the skill or native form owns submission.

Validate the form in Isaac, including the 16-character minimum, exact reason
submission, cancellation, repeated toggles and failures. These scenarios and a live
evidence upload are not covered by the automated suite.

The existing Claude skill-toggle integration journey checks recorded inference
payloads during its three calculation phases: launch recipe, `DISABLED` after off,
and launch recipe after on. Each phase retains completed native parent/child
answers and requires successful real gateway responses, with no recipe header.
It also checks Agent/Task descriptions in those requests: orchestrator instructions during
active phases, native guidance otherwise, without the conflicting native advice to avoid
spawning when unsure.

The `Claude mod · 2.1.290` CI job validates the packaged module and checks event
forwarding and launch-local options. Native request-construction checks cover description
changes across native and CLI on/off/on toggles, a resume input containing a saved
prompt snapshot, retained lifecycle guidance, an unchanged Agent schema, and
ineligible launches. They inspect
Claude's recorded request shapes after deliberately unauthenticated requests; they do not
establish successful inference or delegation quality. To run those component checks locally:

```bash
UCODE_TEST_CLAUDE_BINARY=/absolute/path/to/claude \
UCODE_TEST_CLAUDE_VERSION=2.1.290 \
uv run pytest tests/native_claude/test_mod.py -q
```

See [Claude Mods](https://code.claude.com/docs/en/plugins/mods/overview).

UG passes the resolved routing flags and recipe in the existing launch settings under
`pluginConfigs["ug-smart-router"].options`. Claude supplies these to `register(on, options)`.
`unset` lists originally absent flags because native options cannot carry null values.
The source remains static; no additional launch snapshot file is created.

### Original and routed choices

`~/.ucode/claude-smart-routing-decisions.jsonl` records `original_model` and
`original_subagent_type` from Claude's unmodified Agent input, alongside UG's
`router_model` and `requested_model`. `session_id` plus `tool_use_id` joins a row
to the original transcript call even when tasks run concurrently. These are local
audit fields, not new gateway metrics or an OTel export.

`original_model` is a raw selector (such as `sonnet`), not a resolved model ID.
When Claude omits it, the field stays null; the original agent type is retained,
but no inherited model or counterfactual native choice is guessed. The existing
`requested_model` remains UG's routed target, not Claude's original choice.
Actual execution still requires the child transcript or the separate subagent-start
audit; that event can omit its model. Existing records are not backfilled.

## Savings estimate

Select `SMART_ROUTER_CONFIG_VERSION=subagent_orch_savings_v0_blind_subagent_model` for
Claude savings with blinded subagent routing and orchestration. Select
`subagent_auto_savings_v0_claude_only` for Auto with savings; Codex stays unrouted.
`subagent_auto_savings_v0` enables Auto and savings for both Claude and Codex.
Other presets leave savings off.
Without a preset, `ENABLE_SMART_ROUTING_SAVINGS=1` opts in with legacy routing flags
(`ENABLE_SMART_ROUTING_V2=1` or `ENABLE_SMART_ROUTING_SUBAGENT_ONLY=1`).
`--enable-smart-routing` and managed routing default to `subagent_orch_v0_blind_subagent_model`
unless another known version is selected.
Session off/on hides/restores the row and excludes disabled turns from its totals.
Re-enabling starts a new introduction and requires a new reader acknowledgement
before the explanation can collapse again.

The first savings row above the prompt shows the estimated amount and percentage saved,
or the extra cost, using cached endpoint rates. It replaces the ordinary routing status band.
When a status-line command appends the savings helper's output, the next prompt
collapses that explanation into the cost line: a green `savings: $0.05` segment
with black text, or a yellow
`extra cost: $0.05` segment. The compact segment omits the percentage. The full row
remains available when the status-line command does not support savings or stops
refreshing. Commands that do not invoke the helper keep the full row.
A toggle confirmation or validation warning takes priority until the next turn ends;
the prompt hint still shows routing state. An active orchestrator also shows its
skill version. Rate refresh runs in the background; failure to start its optional
worker preserves the launch and cached prices. Each launch has separate
controls and workspace-scoped prices in its temporary directory, removed on normal exit.
Late refresh and validation results cannot recreate that directory.

Status-line commands can append the helper's output, passing Claude's native JSON input
on stdin. Guard the invocation so the command also works in a plain `claude` launch:

```sh
if [ -n "${UCODE_SMART_ROUTER_PYTHON:-}" ]; then
  "$UCODE_SMART_ROUTER_PYTHON" -P -m ucode.smart_routing.claude_statusline
fi
```

In PowerShell:

```powershell
if ($env:UCODE_SMART_ROUTER_PYTHON) {
  & $env:UCODE_SMART_ROUTER_PYTHON -P -m ucode.smart_routing.claude_statusline
}
```

The helper emits only the colored segment or an empty string. Merge this timing
fragment into the existing `statusLine` settings, preserving its `command` and `type`.
`refreshInterval` is in seconds; `2` keeps the cost line current:

```json
{"statusLine": {"refreshInterval": 2}}
```

UG refreshes its publication every second; the helper
rejects publications older than three seconds. If a reader acknowledgement is more
than five seconds old, the full row returns. Longer status-line refresh intervals
can therefore make the display alternate between the compact segment and full row.
Until the next prompt, the helper returns nothing so only the introduction appears.
The helper reuses the existing estimate without authentication or network requests.
Missing or stale data, disabled routing, incomplete usage and failed saves suppress
savings in both displays. While a request or accounting update is pending, the compact
amount is hidden. The full banner, when in use,
keeps the last completed estimate until fresh accounting replaces it or its rates expire.
Background model steps that finish after the parent turn refresh the estimate without
requiring another prompt, including steps that start after the parent has finished.
The launcher never changes the user's configured status-line command.

Routed children use the main model selected when they run as their baseline.
Auto aliases resolve to their real model, including the saved static-catalog variant;
switching away and back still ends the initial baseline period.
Unrouted children contribute their actual cost to both totals, without a routing saving.
First-prompt routing keeps the pre-routing baseline for main and routed-child work
until the user changes the main model. Each request keeps its baseline across model and
preset changes. Totals and baselines are saved by workspace and native session. They survive mod reloads
and exiting and reopening with `ug claude --resume`. Routing attribution is saved
separately from token totals, even when a child's first response finishes while routing
is off. Restoring that attribution does not change the model native Claude resumes.
After a successful save,
other snapshots and interrupted-write files in that workspace with no writes for
30 days are removed. A workspace
lock coordinates saves and cleanup; it contains no session totals. An expired session
starts fresh accounting on resume. `/clear` starts fresh accounting;
resuming a different session restores that session's own totals. Legacy totals without a session
identity, child routing attribution, or an unambiguous baseline are retained but hide
the estimate. Missing or expired rates, incomplete usage (including requests still
pending when the process exits), and failed usage writes also hide it without blocking model requests.
Rates expire after 24 hours; a visible row disappears when any rate it uses expires.
Totals are retained, and a later priced turn can restore the row. Turning routing off
still saves earlier accepted usage. Launches with savings disabled write no usage
and do not refresh rates.
