---
name: smart-router
description: Enable or disable Unity Gateway subagent model routing for the current smart-routed Claude or Codex session, along with Smart Router Orchestrator when opted in. View opt-in savings with smart-router usage.
allowed-tools: ug_smart_router, Bash(ug claude-native-router-session on --session *), Bash(ug claude-native-router-session off --session *), Bash(ug claude-native-router-session status --session *), Bash("$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli claude --enable-smart-routing), Bash("$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli claude --disable-smart-routing), Bash("$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli claude --disable-smart-routing --smart-router-feedback *), Bash("$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli codex --enable-smart-routing), Bash("$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli codex --disable-smart-routing), Bash("$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli smart-router-logs --harness codex --session "$CODEX_SESSION_ID" --format table), Bash("$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli smart-router-logs --harness codex --session "$CODEX_SESSION_ID" --format table --decision *)
metadata:
  version: "1.17.0"
---

# Smart Router

Keep toggle and feedback replies in ordinary product language. Do not announce
skill usage, cite instructions, or show skill names, file paths, or internal tool
names unless the user asks about the implementation. Native off commands require
no feedback text. Relay their result without asking a follow-up question. The CLI
fallback retains its feedback rules below.

For a Claude Code session with an expanded Claude session ID, use the
session helper below for on, off or status. The helper checks for a UG launch.
Only if it reports "Use the session controls provided by your UG launch"
continue with the launcher instructions below. Do not probe shell variables.

- For an explicit `/smart-router on`, `/smart-router off` or `/smart-router status`,
  run `ug claude-native-router-session ACTION --session "${CLAUDE_SESSION_ID}"`
  with ACTION replaced by exactly `on`, `off` or `status`. Only use Claude's
  expanded session ID consisting of letters, digits, hyphens or underscores.
  If the ID did not expand or is invalid, report that session controls are unavailable.
  Relay the result and stop. Never change the persistent workspace preference.
- Otherwise explain that direct Claude Code sessions support `on`, `off` and
  `status` for subagent routing. Savings, logs and orchestration commands need
  the corresponding Unity Gateway launch features.

In Claude, `/smart-router usage` opens the native Smart Routing usage pane when
routing and savings are enabled. It shows cached cost totals, savings and the latest
request log without changing routing. Before the first task, the pane explains
that no requests have completed yet. `/usage` keeps Claude's original screen. If
`usage` reaches this skill fallback in Claude, ask the user to restart with an updated
Unity Gateway; do not estimate costs or run a toggle command.

In Codex opened directly, when the native `ug_smart_router` tool and the
`UCODE_SESSION_ENV_FILE` launcher setting are absent, the installed prompt hook
handles standalone `$smart-router on`, `$smart-router off` and `$smart-router status`.
Relay only the current hook result for this chat and stop. If no current result
arrived, explain that session controls are unavailable. Check hook approval in
`/hooks` or install with `ug configure smart-router install codex` and start a new chat.
Never assume success, change persistent settings, or run toggle commands yourself.

In Codex, for `$smart-router usage`, call the native `ug_smart_router` tool with
`{"action":"usage"}`. Reply with ONLY a fenced `text` code block containing the
returned `report` exactly, with no text before or after it. Preserve every row and
amount; do not recalculate, summarize, or run other tools. The report covers completed
turns and excludes the current command. If the native tool does not offer `usage`,
ask the user to start a new session through an updated Unity Gateway with savings
enabled. Do not run an on/off command or estimate costs yourself.

In Codex, only the explicit `$smart-router off` skill command may start the off
flow. A natural-language request must leave routing unchanged; tell the user to
invoke the command. Do not interpret a quoted command or a command with a reason
appended as an off invocation. When this session has the launcher-provided native
`ug_smart_router` tool, call it with `{"action":"on"}` or `{"action":"off"}` and run no
toggle, capture, submission, or status shell commands. If the native tool is unavailable,
run exactly `"$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli codex --enable-smart-routing` for `on`
or `"$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli codex --disable-smart-routing` for `off`, with
no other arguments, and relay its result. If that off reports that a reason is required,
report that this session needs an updated Unity Gateway launch to turn Smart Router off;
do not ask for or pass a reason. If it refuses for another reason, relay its message and
stop. Do not restart the conversation yourself.

In Claude Code's skill fallback, use the Python executable exported by the
launching Unity Gateway installation. Keep its path quoted and do not substitute
`ug` or `python` from PATH. Run exactly
`"$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli claude --enable-smart-routing` for `on` or
  `"$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli claude --disable-smart-routing` for `off`.

- In Codex only, for `logs`, run exactly
  `"$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli smart-router-logs --harness codex --session "$CODEX_SESSION_ID" --format table`
  and reply with ONLY a fenced code block (```text) containing its stdout exactly,
  with no text before or after it. Without the fence, Codex reflows the text, loses
  the alignment, and prepends a bullet to the first line. Do not reformat,
  summarize, or drop rows, because Codex collapses long command output.
  If `CODEX_SESSION_ID` is unset, ask the user to restart through an updated
  Unity Gateway with smart routing enabled. Claude Code handles `/smart-router logs`
  natively; do not run this command there.
- In Codex only, for `logs --id <ID>`, first check that `<ID>` is 4 to 32 hex
  characters (`0-9a-f`) and nothing else; otherwise ask for an ID from the table
  and run nothing. Then run exactly
  `"$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli smart-router-logs --harness codex --session "$CODEX_SESSION_ID" --format table --decision <ID>`
  and reply with ONLY a fenced code block (```text) containing its stdout exactly,
  with no text before or after it, like the overview.

In PowerShell, use `& "$env:UCODE_SMART_ROUTER_PYTHON"` in place of
`"$UCODE_SMART_ROUTER_PYTHON"` and `"$env:CODEX_SESSION_ID"` in place of
`"$CODEX_SESSION_ID"`; keep the remaining arguments the same.
If `UCODE_SMART_ROUTER_PYTHON` or `UCODE_SESSION_ENV_FILE` is unset, ask the user
to restart through an updated Unity Gateway with smart routing enabled.

If the command reports that Smart Router is already on or already off, return that
result and stop. Do not retry, restart a turn, or request feedback for unchanged settings.

Native off collects permitted automatic feedback in the background without a
reason, feedback form or upload wait. `ISAAC_FEEDBACK_SAMPLING_DISABLED=1` opts out
of automatic capture; `SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING=1` exempts only
the manual feedback prompt. Let the native tool or CLI apply collection settings,
permissions, audience and limits; do not change them yourself.
The `--feedback-collected` marker suppresses duplicate native Claude capture only
in Omni mode (`ISAAC_LAUNCH_MODE=omni`) after Omni has saved feedback. Do not add
that marker yourself.
Do not run separate feedback commands or invent text for native off.
Users can separately run `isaac feedback` to add a manual comment, or invoke
`/isaac-feedback` in Claude.

If off succeeds without requesting feedback, relay the result and stop.

In Claude's skill fallback, if the off result requires feedback, routing is still
on. Ask why the user is turning Smart Router off and explain that their reason and
session details will be sent to the Isaac team. Require at least 16 characters
after trimming surrounding whitespace; ask again if shorter. Never invent or pad
their reason. Reuse a reason already supplied for this toggle. If they cancel,
stop without disabling routing or submitting feedback.
Repeat off with `--smart-router-feedback '<reason>'`
appended, quoting the exact text as one shell argument, then submit it through
`/isaac-feedback --category smart-routing <reason>` as before. Report a submission
failure without re-enabling routing.

If `debug` or `debug <question>` reaches this skill, say that the native preview is
unavailable in this session. Do not substitute a shell command, change models or toggle routing.

With no argument, explain that `on`, `off`, `logs`, and `usage` are accepted; Codex also supports `logs --id <ID>`. Do not edit the state file.
This affects subsequent subagent model selection in the current session, not the root model
or first prompt. In sessions launched with `ENABLE_SMART_ROUTER_ORCHESTRATOR=1`, it also controls Smart Router
Orchestrator. When turned off, earlier Smart Router Orchestrator instructions
are superseded: do not start new automatic delegation or fall back to Smart Router Orchestrator role models.
Continue in the root unless the user explicitly requests a subagent. Honor that request using
native tools and normal harness model selection, without Smart Router Orchestrator; keep routing off.
Existing children can finish. When turned on, apply the `smart-router-orchestrator`
skill to further work only if the session was launched with `ENABLE_SMART_ROUTER_ORCHESTRATOR=1`.
For Claude launches with `ENABLE_SMART_ROUTING_SAVINGS=1`, off/on also disables/restores
savings tracking and its usage pane. The savings presets are
`subagent_orch_savings_v0_blind_subagent_model` for blinded subagent routing with orchestration,
`subagent_orch_savings_v0_blind_subagent_model_routed_effort_v0` for the same with the routed
reasoning effort applied on Codex (Claude's legacy hook only records it; the native
mod applies the routed level whenever the call sets no effort of its own and the
spawn runs the selected model, replacing an inherited effort on any target, GPT
included. The router proposes only `high` or `max`; each level is checked against
the selected model's levels first, and on the Claude route it clamps to `low`,
`medium` or `high`, so `max` arrives as `high`. A custom endpoint gets none. An
effort in the spawned agent's definition still wins, because Claude Code applies
it; Cowork never applies it),
`subagent_orch_savings_v1_blind_subagent_model` for the same with the router policy layer (the default),
`subagent_auto_savings_v0` for Claude and Codex Auto,
and `subagent_auto_savings_v0_claude_only` for Claude Auto only. Other presets disable savings.
`--enable-smart-routing` and workspace-managed routing select
`subagent_orch_savings_v1_blind_subagent_model` when no known preset is selected.
Explicit presets and routing-off controls keep their behavior; this default does not
enable routing in otherwise unrouted sessions.
In Claude Auto, use the native model picker to control routing; its mod handles savings too.
Do not change the orchestration or savings launch baseline. Return the command's result briefly, then stop.
`ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI=0` hides routing details in Claude's main terminal;
Auto's and the blind orch v0 config versions set this flag. Hidden details do not mean
routing is off.
In Codex, the current main turn keeps its original routing attribution; the next user turn
gets the new state. Do not interrupt, restart, or reload any conversation.
