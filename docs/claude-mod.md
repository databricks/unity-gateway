# Claude mod entry point

UG's Claude launcher loads `hooks/register.ts` through the existing launch-scoped
`ug-smart-router` plugin in sessions launched with smart routing. Claude Code 2.1.323 or
newer is required.

Orchestrated headless launches (`claude -p`/`isaac -p` with the orchestrator enabled) wait
for background helpers by default on Claude Code 2.1.325 or newer, using a five-minute
per-helper inactivity window. Set `UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_MS` to `0` to opt out
or to another number of milliseconds to tune; five minutes is a starting point, not a
measured default. The wait applies to the existing launch-scoped mod, including after
routing is turned off in the session. Interactive sessions and launches with an explicit
`CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS` keep their existing wait behavior, including zero.

The mod tracks child output and tool activity locally, extending the finite native
wait limit while work progresses. Quiet Bash calls keep their explicit timeout
plus ten seconds for delivery; other quiet operations use the inactivity window.
A child waiting on descendants is covered by their activity. Each running branch
keeps its own deadline, so a stalled branch does not stop a healthy sibling.

On inactivity, the mod requests one inspection in the parent conversation, limited
to two model steps and 60 seconds within the caller's permissions and budget.
Completion notifications still deliver results. The inspection can be the final
answer if no later completion arrives; it does not prove that quiet work succeeded.
No periodic model checks are added. A failed observation or abort stops supervision
and blocks further inspection steps, leaving the last finite native limit in place.

The native wait limit never falls below its ten-minute default. Clear, resume and
exit restore the original setting unless another writer changed it. Keep the
caller's normal cost and execution limits.

When the session still ends with helpers running — after an opt-out, a host that
cannot observe the session, or the wait limit — the answer-delivery wrapper prints
`incomplete: N helper(s) still running: <agent ids>` to stderr and exits 1 instead
of reporting success. This applies to orchestrated print launches whose output the
wrapper buffers, including ones that opted out of the wait; launches reading
`--input-format stream-json` keep the native live passthrough with its own exit
status, and plain headless launches without the orchestrator do not run the
wrapper at all.

Managed routing and `--enable-smart-routing` default to
`subagent_orch_v0_router_policies_v3`, with savings on and Auto off.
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
` · N subagents running: <name> <model> <elapsed> <tools>, ...` while Claude's native agent list has
running agents (singular for one). Names are the routing mod's animals; elapsed time counts from
when the row first saw the helper and rounds down to 5 s steps, then minutes, then hours. `<tools>` names the tools the helper has in flight, joined with `+`, truncated to 24 characters (possibly mid-name), and omitted when it has none. Entries
past a 90-character budget collapse to `+N more`. With
`ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI=0` the model is left out. The model is the launched one from
the spawn receipt. Helpers with no routing record list by their description and show no model.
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
routing launches use this path. The launch directory (`~/.ucode/claude-v2-*`) remains after ug
exits while a Claude background job names it or any job state is unreadable; a later launch prunes
it once no job can name it. Print-mode and relayed launches (whose settings hold OAuth) always use
a temporary directory.

`ug claude agents` passes `--settings` and `--plugin-dir` to the agent view and its dispatched
sessions. It uses subagent-only routing, without first-prompt routing, per-prompt routing or Auto.
Each dispatched session has an independent `/smart-router on|off` switch: its controls fall back
to the launch defaults until written, and writes without a valid session ID are refused. Other
launches share one switch across their sessions, as before.

The same entry point routes Agent/Task calls in a native `tool.call` hook. It pipes the
call as JSON to `ug claude-router-hook route-subagent-mod`, whose argument list arrives in
the `routeCommand` plugin option, and continues with the original input. The matching
`agent.spawn` hook applies the selected model, preserving the agent's type, prompt,
name and permissions. The routing response carries `model` and `rationale`, and may add
an `effort`, a `requires_exact_launch` flag and an orchestrator brief as `prompt`; the model
retains Claude's `[1m]` context hint for eligible GPT models. A brief is used only when it
ends with the parent's exact assignment and fits the size cap; otherwise the spawn keeps
its own prompt.
New native launches offer task roles without generated model-specific agent types.
Smart Router chooses the execution model independently of the requested role or name.

Claude may review an Agent call server-side before a mod sees its streamed response. When
Claude's local auto-mode fallback check is on — the default, with
`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `DISABLE_TELEMETRY` and `DO_NOT_TRACK` unset —
a native `turn.step` hook holds a reply that contains Agent calls until the router has
answered for each one, then replaces that `description` with
`<animal> · <model> · <task>` before the call is recorded, so the collapsed parallel-agent
header and the task list show the routed label. When the router also returned a brief, the
same rewrite replaces the `prompt` only if Claude's permission check returns `ask` for both
the original and the rewritten call, so the local review still covers the exact prompt the
child receives.

The prompt hook promises that attach only on a turn whose Claude permission mode is `auto` or
`plan`, with the main TUI on and no Auto models. Any other turn gets the full-brief instruction,
the root writes the request itself, and no spawn of that turn is composed.

If either check returns `allow` or `deny`, or fails, the spawn is refused with a message to
re-spawn with the full request written into the prompt. Every brief-less spawn with a held brief
in that step is refused.

A re-spawn counts as carrying the request only when the request is written as its own
consecutive lines, after normalizing line endings, inner spacing and blank lines. Codex keeps its
exact-prefix check.

From the step after a refusal, every later owner spawn of the same turn sends `_brief_retry`.
The hook then composes nothing, the router routes the exact text the child receives, and the mod
forwards it as written, so none of them is refused again. The state ends with the turn, and the
next turn starts fresh.

The rewrite voids the server-side verdict, so the local fallback check re-approves the
rewritten call; that is one extra local auto-mode check per routed launch. When the fallback
check is off (Claude's own read: any non-empty `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` or
`DISABLE_TELEMETRY`, `DO_NOT_TRACK` set to 1/true/yes/on, or `CLAUDE_CODE_AUTO_MODE_SERVER=1`
keeps the server's verdict), the stream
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
display files keep the receipts across resume. Native task descriptions, agent addresses and
permissions are unchanged, and prompts change only through the reviewed brief rewrite above.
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

While an installed skill is directing the session, the routing hooks record it beside the
session controls, and `tool.describe` keeps the routing guidance without the orchestrator advice.
In orchestrated sessions a spawn of a `ug-smart-router:<role>` agent is refused while that skill is active, with the reason "an installed skill is directing this session; use its own agents or general-purpose", and the spawn does not run. Routing-only sessions keep their routed spawns.

When the session's transcript shows a spawn of an agent type the caller defined (a plugin,
project or user agent such as `~/.claude/agents/<name>.md`, not `ug-smart-router:` roles and
not Claude Code's built-ins), the same hooks deliver a short step-aside instead of the
workflow:
"The caller's own agent types direct this session; follow their delegation protocol." A
submitted prompt that names a plugin-qualified type (`plugin:agent`) gets its own
turn-scoped notice for that turn; a bare project or user agent name in a prompt is not
matched. The mention is deliberately turn-only — a question or a pasted log names agent
types too, so only a recorded spawn settles the step-aside for the session — and the
notice says so. A plugin the launch loads through `--plugin-dir` lives outside Claude's
plugin cache, so the launch records those roots beside the session controls and the
lookups read them. The spawn signal is recorded in the same sidecar as the
installed-skill one, spawns of `ug-smart-router:` agents are not refused for it,
and subagent routing stays on. Unlike an installed-skill session, the Agent tool
description keeps the orchestrator's delegation advice for such sessions: a caller-agent
session has no competing built-in delegation rules to suppress, and the notice's
precedence rule covers that advice. The orchestrator context also labels itself as Unity
Gateway guidance, not the user's words, and defers to delegation instructions from the
user, CLAUDE.md, a skill, a plugin agent or the prompt.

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
only the hold hook can add latency.

The hold hook runs before every `Read` and `Bash` call in a routed session, root session
included. It runs the poll module directly rather than the `ug` CLI, whose import alone took
about 230 ms per call. On a development install, measured over six runs, a call that is not a
subagent poll now costs about 40 ms in the hook, and a subagent poll of a finished task costs
about 200 ms because it also loads the routing gate.

Inside a subagent, a poll of a *running* background task is held in the hook process
until the task exits, the file changes past `min_hold` (60 s), or a 540 s ceiling, and
then continues with its input unchanged. A poll is one of:

- a `TaskOutput` call with `block: false` (a blocking `TaskOutput`, the default, waits
  inside the tool call and is never held or counted);
- a `BashOutput` call;
- a read of the session's background-task output file `…/<session>/tasks/<id>.output`;
- a Bash command built only from sleeps and `cat`/`tail`/`head`/`wc` of that path.

The first poll of a task is never held or denied, and a finished task's output passes at
once even past the backstop below. The poll key carries the read window or command, so
paging through a running task's output is never held; only re-reading the same slice is.
The hold keeps the 64 most recent reads per session, so an older read's next poll is a
first poll again.

The recorder runs after each completed poll. It counts consecutive byte-identical poll
results (timestamps and durations stripped) per subagent, and consecutive polls of the same
read as turns: paging through a log, which reads a new window each time, never adds turns. A
denied call skips `PostToolUse`, so it is not counted. After 20 identical results, or 300
turns while the output is still the one the last release saw, the next repeat of that same
read of an already-observed running task is held for the hold ceiling and then denied with a reason
pointing at the completion notification, so a denied loop is paced like held polls. A log
that keeps growing is never denied on the turn limit. Reading a finished task's output clears that subagent's counters, so
the denial lasts until the subagent reads a completed task, which is what the completion
notification leads it to do. A task-id poll whose output file cannot be resolved is never
denied, since its status is unknown.

Both hooks fail open on any error, unknown shape, or root-session call. A session that
turns smart routing off through its controls, or whose controls become unreadable, stops
holding immediately. The hold ceiling stays below the hold hook's 600 s timeout, so a
stalled hook can never gate a tool call.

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

On Claude Code 2.1.321+, known UC routes carry recipes; classified legacy routes omit UG-written recipes while preserving caller-owned ones. Older or
unknown versions stay ungated. Native aliases use their configured defaults; unreadable routes use
unclassified behavior, which can send recipes to legacy. Marker-only sessions preserve callers' recipes.

`CLAUDE_CODE_EXTRA_BODY` is process-wide. On 2.1.321+:
- Compatible steps may run together; a matching engine capture or first chunk releases a child.
- After one second of contention, UG may warn and use unclassified behavior; legacy may reject a recipe.
- The gate deadline is nine seconds or remaining budget minus one second, if shorter (minimum zero); host I/O can extend it.
- Successful settings reads are cached per turn; failed reads retry, each bounded at 500 ms.
The gateway must support body-recipe parsing.

A ug-launched session gets a root `default_model` in its request body, routed or not. `ug`
resolves it into the `UG_CLAUDE_DEFAULT_MODEL` marker, and the recipe mod copies a non-empty
marker into `CLAUDE_CODE_EXTRA_BODY`:

- The workspace's managed default (`state["claude_default_model"]`), if set.
- Otherwise the first `env.ANTHROPIC_MODEL` across Claude's settings tiers (managed tier — `managed-settings.d` drop-ins over the base `managed-settings.json` — then project-local, project, user), then the first `model` across the same tiers. The managed `env.ANTHROPIC_MODEL` that ug itself last applied is skipped. `ucode-settings.json` is never read as a model source. Shell-exported `ANTHROPIC_MODEL` is not read either: only settings files are, as with `--model`.
- An Auto alias reports its target from `modelOverrides` (managed, then `ucode-settings.json`) or ug's Auto configuration. An unverifiable target reports nothing and never falls through to a lower tier.
- `--model`, budget recommendations, and ug's own picks never feed it. A non-empty marker replaces any existing `default_model` in the body. An empty marker sets nothing and keeps the caller's `default_model`; the mod never removes one. A nested `ug claude` with no default of its own, however, clears the parent ug session's inherited `default_model` at launch (only when it matches the parent's marker), so one workspace's default is never attributed to another; caller-set fields stay untouched.

Relayed launches send it too.

The baseline comes from native plugin options and survives `/clear`, `/compact`, and
plugin reloads. Toggles affect future requests and newly spawned hooks; already running
child processes retain their inherited environment. No toggle rewrites settings.

An explicit `/smart-router on|off` also replaces the session controls that routing hooks
apply over the environment, so an "off" saved earlier by the CLI or the skill cannot
outlast the command. The mod writes no file itself: on uses UG's existing CLI, while
native off invokes `ucode.smart_routing.session_env --disable-smart-routing` for a
structured transition result. Both use the shared control writer, which locks the
read/compare/replace operation across processes. Session start restores only the launch
baseline, so an override saved before `/clear` still survives it. Native component tests
exercise the real writer; module tests replace the process boundary.

Outside Auto, successful native OFF commands also save the choice in Claude's plugin
store by native conversation ID. Relaunching that conversation restores OFF into the new
controls file and process environment without collecting feedback again. Native ON removes
the saved OFF choice, including when validation temporarily keeps routing off. New
conversations use their launch default; Auto uses its restored model selection. Each saved
OFF carries a timestamp, so it survives within 30 days of its last save or restore. The first
session start of a routed launch (Auto and explicit enable included; a launch without routing
never touches the store) drops older entries, after routing is set and without waiting for it,
and treats a timestamp more than a day ahead of the clock as expired. Restoring a saved OFF
refreshes its timestamp. An entry saved before timestamps existed is still restored and is
refreshed when its conversation is resumed; one whose conversation is never resumed stays in
the store. An older version of the mod reads only those untimestamped entries, so after this
version saves a timestamp, a downgrade or another install sharing the store loses the saved OFF
and starts with the launch default. A launch with `--enable-smart-routing` passes the mod an
`explicitEnable` option, so that process never restores a saved OFF and does not refresh its
timestamp. CLI/skill-only
toggles still affect the current process's controls. The mod cannot observe these cases, so a
saved OFF survives them:

- A skill or CLI ON leaves the saved OFF in place for the next resume.
- An explicit `--enable-smart-routing` launch skips the saved OFF but leaves it stored, so the next
  plain resume turns routing off again.
- A plugin reload re-applies the saved OFF once, unless the launch was an explicit enable.

To clear a saved OFF, run `/smart-router on` in the resumed conversation.

The [routing-off feedback rules](../README.md#routing-off-feedback) define collection
controls, prompt exemptions and Omni handling for both native agents.
For an eligible `/smart-router off`, the command hands off the native session and
pre-switch routing context, then
confirms the writer's enabled-to-disabled transition using the same feedback ID.
An already-off result does not confirm a report. Repeated off
commands do not collect again, and capture failure does not prevent switching off.
Isaac selects the preceding task from the captured transcript, excluding routing
commands. The optional `run_id` is correlation metadata, not the report's task
selector; a missing value does not prevent that lookup.
The structured result does not depend on terminal width or quiet output. A missing
acknowledgement leaves a successful off in place without confirming capture.

Leaving Auto through `/model` still requires a reason of at least 16 characters
after trimming surrounding whitespace when the feedback rule is enabled and the
prompt is not skipped.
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

When manual feedback is enabled, `/isaac-feedback` uses the native
form, evidence capture, and background uploader. It remains available
after routing is turned off so users can report on an earlier routed task. It asks
for a category when none was supplied, and for feedback text when the invocation is empty.
`/isaac-feedback --category smart-routing <text>` submits directly. Smart-routing
feedback follows four rules:

- A report keeps the task it started with through failed form opens, empty
  retries and later work. Choosing a non-Auto model in `/model` starts a turn-off
  report; choosing the same model again retries it, and reselecting Auto ends it.
  Reselecting Auto also ends a manual report whose form has not opened yet, with
  retry guidance.
- When later work starts, the form shows an earlier-task notice and, when known,
  a prompt preview. Empty sessions report that no earlier task was found.
- To report the latest task, cancel and reopen, enter new feedback text, or
  choose a different model. Cancel or Escape during preparation uploads nothing.
- Changing sessions ends the report; open a new report in the current session.

The native flow does not generate an agent note. Other reports retain their text-only
transport and do not receive an evidence feedback ID. `/isaac-feedback retry <id>` uploads the saved
snapshot in the background without capturing it again.

The submission and its sending/completion messages make no model requests and
need no updated Isaac skill instructions. Explicit inspection and local-preview
requests still use the existing skill. Earlier targets, agent notes, and additional
files remain available through the existing Isaac CLI options.

Claude sessions launched without smart routing use the existing feedback skill.

The opt-in `ISAAC_DEBUG_CHAT_ENABLED=1` preview adds `/smart-router debug [question]`.
It investigates the latest task and its captured children in a separate pane. Claude
places it beside the transcript when space allows, or above the prompt. Answers use
Markdown with separate question, answer and follow-up controls.

The preview requires a debug-enabled Isaac client and receiver. Keep it disabled
until both are released.
An older Isaac build cannot run the diagnosis and directs users to `/isaac-feedback`,
including after session resume. Choose **New investigation** after upgrading Isaac.

Opening the pane displays an automatic-feedback notice. Submitting a question saves
a bounded local capture; a question supplied in the command starts this immediately. Questions,
answers, failures and cancellations are saved under the same feedback ID and uploaded
in the background. Follow-ups and session resume reuse the original capture. Reports
show the latest exchange and retain the complete conversation separately from independent
analysis. Reporters need no direct access to stored feedback or internal telemetry.

Diagnostics use the session's model, resolving Auto to its real model. They have no tools,
do not inherit the full conversation, and stop after 45 seconds. Instructions ask for
short, plain-language answers. The reply budget is 2,048 tokens, leaving room for the
native client's reasoning allowance within the 4,096-token request limit.
Saved answers are limited to 32 KiB of UTF-8 text, with a visible truncation notice.
Follow-up context retains the latest exchange, shortening it when needed to fit.
The main session's model, effort, routing controls and children remain unchanged.
**Details** shows the selected task, feedback ID, model, timing and output tokens.

Closing or stopping before capture dispatch prevents capture and inference. Once capture
has started, it finishes saving feedback; stopping cancels the diagnosis and preserves
that feedback with a cancellation result. A question
cancelled before task selection stays in the input until the session ends. Failed capture
or delivery can be retried explicitly; a pending result must be saved before another follow-up. **New
investigation** starts a separate feedback ID. Model calls are not retried automatically.
The first preview supports Claude terminal; Codex and selecting older tasks remain follow-ups.

Each submission passes Claude's native session ID and the current routing controls
to Isaac. Valid session-file overrides are copied into that child process's environment,
so turning routing off or back on cannot change the report's recorded settings.
These settings describe submission time; subagent execution still requires routing-log
evidence. An invalid controls file remains unverified.

Manual uploads belong to the running Claude session. Keep it open until completion;
if interrupted, retry the saved evidence ID on the same machine. If capture did not
finish, submit the feedback again. The automatic collector accepts prepare and
commit in either order, using the same feedback ID and saved routing state.
A rejected handoff is recorded
in Claude's debug log without interrupting off. Unconfirmed preparations create
no report and are discarded when the sampler processes its expired queue entries.
Evidence is collected in the background: the selected task stays fixed,
while transcript and file snapshots reflect capture time and available file history.

`isaac-feedback.ts` owns this Databricks-specific policy, form, and submission.
`register.ts` binds routing callbacks before the off handler and handles the on
command. Claude's mod compiler requires engine
API calls to stay in the file that receives `$`.
`routing-state.ts` supplies the shared enabled check; launch options, live
environment values, and resolved session overrides use the same check on their
respective values.

The direct CLI and skill fallback keep the existing reason requirement when
feedback is enabled and no prompt exemption applies. The CLI validates the
`--smart-router-feedback` argument but submits no feedback itself. Claude's skill
fallback collects the reason and submits it through `/isaac-feedback` after a
successful toggle. Omnigent's Codex CLI menu-state guard remains independent of
feedback: use its model menu so the UI and session controls stay synchronized.

Component and native plugin tests cover prompt-free off, failed controls,
duplicate commands, optional collector failures, and the retained manual form.
They do not establish live receiver acceptance or deployed analysis.

The existing Claude skill-toggle integration journey checks recorded inference
payloads during its three calculation phases: launch recipe, `DISABLED` after off,
and launch recipe after on. Each phase retains completed native parent/child
answers and requires successful real gateway responses, with no recipe header.
It also checks Agent/Task descriptions in those requests: orchestrator instructions during
active phases, native guidance otherwise, without the conflicting native advice to avoid
spawning when unsure.

The two `Claude mod · 2.1.323` CI jobs take turns through the test list (`UG_NATIVE_SHARD`).
Together they validate the packaged module and check event
forwarding and launch-local options. Native request-construction checks cover description
changes across native and CLI on/off/on toggles, a resume input containing a saved
prompt snapshot, retained lifecycle guidance, an unchanged Agent schema, and
ineligible launches. They inspect
Claude's recorded request shapes after deliberately unauthenticated requests; they do not
establish successful inference or delegation quality. To run those component checks locally:

```bash
UCODE_TEST_CLAUDE_BINARY=/absolute/path/to/claude \
UCODE_TEST_CLAUDE_VERSION=2.1.323 \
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
`subagent_orch_savings_v1_blind_subagent_model` for the same with the router policy layer.
Select
`subagent_auto_savings_v0_claude_only` for Auto with savings; Codex stays unrouted.
`subagent_auto_savings_v0` enables Auto and savings for both Claude and Codex.
Other presets, except the default, leave savings off.
Without a preset, `ENABLE_SMART_ROUTING_SAVINGS=1` opts in with legacy routing flags
(`ENABLE_SMART_ROUTING_V2=1` or `ENABLE_SMART_ROUTING_SUBAGENT_ONLY=1`).
`--enable-smart-routing` and managed routing default to `subagent_orch_v0_router_policies_v3` (savings on)
unless another known version is selected.
Savings amounts appear on demand. `/smart-router usage` opens a UG pane with actual and baseline
estimated gateway costs and a request log. Each completed response shows its completion
age, served model, baseline model, would-cost, actual cost and savings. Positive savings use green;
negative savings use yellow. Sub-cent request costs keep six decimal places (amounts
below one millionth of a dollar are labeled). The table wraps model names and uses
labeled rows in narrow terminals. A green summary row shows savings;
extra cost uses yellow. These figures cover completed work while Smart Routing
and savings were enabled. A separate context row shows Claude's cached token count,
window size and percentage used when available; it describes the current context,
not cumulative usage. **Session elapsed** uses Claude's session start time, including
time away before a resume; `/clear` resets it. It is not active time or API duration.
The per-model cost and input, output and cache-token breakdown follows the request log.
The log retains the latest 200 responses, oldest first. Older totals are preserved and
the pane labels missing history, including sessions created before request recording.
Requests that use their baseline model still appear with zero savings. Would-cost uses
the same accepted tokens at the baseline model's cached endpoint rates, not an estimate
of how many tokens that model would have generated. Claude's `/usage` always opens its
built-in screen, with its original arguments and behavior.
Press **U** or select **Open Claude's Usage screen**
to see Claude's full Usage screen, including its API and wall durations, code-change
counts, plan limits and own price estimates. Esc closes the pane. Claude exposes no
render site inside that tab, so the UG pane is separate. Turning routing off closes
an open UG pane, including after its estimate has expired.
Before the first task, the pane shows that there are no completed requests yet,
alongside available native session figures and the button for Claude's Usage screen.
It fills in costs after completed responses are priced. Pending, incomplete or expired
usage keeps the pane available but hides dollar amounts.
Without routing, enabled savings or readable session state, `/smart-router usage`
reports that usage is unavailable and points to `/usage`.
A panel-opening failure also points to `/usage`. The command does not change routing settings.
UG requests full-window placement; Claude chooses
the supported layout and scrolls overflowing content.

There is no automatic savings banner or cost-line amount. Routing confirmations,
validation warnings and the prompt's routing indicator retain their native places.
Session off/on excludes disabled turns from the totals. Missing, incomplete, expired
or not-yet-priced usage suppresses the amount, including while a request or accounting
update is pending. The background pricer computes the breakdown and savings from
the same saved usage and price-cache snapshot. Opening `/smart-router usage` makes no model,
token-count or price-refresh request and never waits for a pricing calculation.

Rate refresh runs in the background; failure to start its optional worker preserves
the launch and cached prices. Each launch has separate controls and workspace-scoped
prices in its temporary directory, removed on normal exit. Late refresh and validation
results cannot recreate that directory. Background model steps that finish after the
parent turn refresh the estimate without another prompt.

The session-bound `UCODE_CLAUDE_SAVINGS` publication remains available to web consumers,
with the existing pending, expiry and activation fields. It always sets `compact:false`,
so an installed `ucode.smart_routing.claude_statusline` helper emits nothing. That helper
is retained for compatibility with older launchers. UG never rewrites the user's
configured status-line command.
If you added a `ucode.smart_routing.claude_statusline` invocation for savings,
remove it from your status-line command. You can also remove `refreshInterval: 2`
if you added that polling only for savings; keep it if other segments need it.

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
Rates expire after 24 hours; the amount disappears when any rate it uses expires.
Totals are retained, and a later priced turn can restore the estimate. Turning routing off
still saves earlier accepted usage. Launches with savings disabled write no usage
and do not refresh rates.
