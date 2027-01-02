# Smart Router Orchestrator

UG bundles the `smart-router-orchestrator` workflow and five Claude role definitions.
Smart-routed Claude and Codex launches install and activate this skill alongside
`smart-router` with `SMART_ROUTER_CONFIG_VERSION=subagent_auto_v0`, `subagent_orch_v0`, `subagent_orch_v1`, or
`subagent_orch_v2`. With `--enable-smart-routing` or workspace smart routing and no other
version set, the default `subagent_orch_v0_router_policies_v3` installs both skills for Claude and Codex.
Its opt-in `subagent_orch_v0_router_policies_v3_compact_root_v0` revision also activates both
skills and shortens Claude's root guidance. The opt-in
`subagent_orch_v0_router_policies_v3_compact_codex_v0` revision instead shortens Codex's
hook workflow without changing Claude or routing. An explicitly selected
`subagent_orch_v0_claude_only` keeps Codex unrouted.
The `subagent_orch_v0_router_policies_v3_compact_root_v1` revision also activates both skills,
shortens Claude's root guidance, and disables Claude subagent progress summaries.
UG expands the selected version into the session's feature flags. The `subagent_orch_v1` revision
enables both V2 and subagent-only routing flags alongside orchestration; subagent-only still
takes precedence, so the first prompt is not routed. `first_prompt_and_subagent_orch_v0`
routes the first prompt with orchestration on; for Claude, the workflow reaches the prompt UG
re-sends after switching to the routed model. `first_prompt_and_subagent_orch_v0_claude_only`
does the same for Claude and leaves Codex unrouted.
`subagent_orch_v2` is an alias of `subagent_orch_v1` for both agents; it previously
selected the removed Codex orchestration runtime relay. Routed Codex launches require
version 0.171.0 or newer.
The existing `ENABLE_SMART_ROUTER_ORCHESTRATOR=1` opt-in remains supported when
`SMART_ROUTER_CONFIG_VERSION` is unset; `subagent_only_v0` explicitly leaves orchestration off.
Otherwise the feature is off; routing alone installs only `smart-router`.

## Codex owner-contract delivery

Routed `ug codex` sessions have no local provider relay. The orchestrator hook delivers
the complete bundled skill on every root turn, except the compact Codex revision, which
delivers a compact workflow and the full marked owner contract with a pointer to the full
skill. When the bundled skill carries delegated-owner markers the hook instructs the parent
to include the contract in each child brief. Without those markers the hook delivers the
workflow only and the parent's existing delegation instructions apply. Long paths shorten the
compact workflow to keep the full path intact. If the owner contract itself cannot fit, the
hook directs the root to read it from that path before delegating. If even the path cannot fit,
the hook supersedes earlier orchestration guidance and directs the root to work directly.

`SKILL.claude.md` and `SKILL.codex.md` hold each agent's instructions. UG installs
the selected file as `SKILL.md` and injects that same version through the hooks.
Role definitions and other bundle resources remain shared.

The workflow is injected before root prompts and after compaction. The hook checks
the feature flag, UG session, and current routing controls. The skill uses that
activation context without running a separate check before delegation.
Turning Smart Router off through its skill stops new automatic delegation and
supersedes the previous workflow. Turning it on restores orchestration only in
opted-in sessions. A change made outside the conversation is observed at the next
prompt or compaction; model routing still checks the controls for each subagent.
An installed skill or saved model preference cannot enable orchestration.
Explicit user requests for subagents still use native harness behavior while routing
is off, without the Smart Router Orchestrator workflow.
User instructions take precedence, and easy tasks remain in the root.

When a Claude session invokes an installed skill (a user, project or plugin skill; built-in
skills and UG's own skills do not count), the prompt and compaction hook replaces this
workflow with one line deferring to that skill, and spawns of `ug-smart-router:<role>`
agents are denied by the routing hook, in both the native mod and the PreToolUse path. The
Agent tool description drops the orchestrator advice too. The hook reads only the transcript
bytes appended since its last call, so long sessions stay within the hook timeout.

On Claude, a finished helper leaves an acceptance receipt of the files it edited through
Edit, Write or NotebookEdit. The root receives it before the standing context when the helper's
result or completion notification arrives, so it can read `git diff` for those files before
accepting. Codex has no receipts and keeps its own guidance. `tests/test_orchestrator_acceptance.py`
covers receipt delivery, the 10,000-character cap and cleanup.

A Claude session whose transcript shows spawns of caller-defined agent types (a plugin,
project or user agent, not `ug-smart-router:` roles and not Claude Code's built-ins) gets
the same one-line step-aside, recorded in the same sidecar; spawns of `ug-smart-router:` agents are
not refused for it, and subagent routing stays on. A prompt that names a plugin-qualified
type gets a turn-scoped notice for that turn — only a recorded spawn settles the step-aside,
so a question or a pasted log naming a type never withdraws the workflow for the session.
Plugins loaded through `--plugin-dir` sit outside Claude's plugin cache, so the launch
records their roots beside the session controls for these lookups. The Agent tool
description keeps the orchestrator's delegation advice for such sessions; the
step-aside notice's precedence rule covers it.

Claude loads the bundled roles as `ug-smart-router:<role>` in its temporary
routing plugin. Claude omits model overrides; its bundled roles default to Sonnet.
Codex requests Luna without a reasoning effort override. The routing hook can
replace the requested model.
Role instructions belong in each task prompt because routing may replace the
requested Claude role or Codex model. Hook approval in the native `/hooks` UI
is still required where the harness prompts for it.

## Claude answer delivery

Orchestrated Claude print-mode launches (`ug claude -- -p`) let the parent deliver an
accepted child answer verbatim. The parent ends with a selection or a composition:

```json
{"use_agent_answer":"<agentId>"}
{"answer_parts":["Introduction\n\n",{"use_agent_answer":"<agentId>"},"\n\nAdditional findings"]}
```

Parts are joined unchanged; a composition without a child must contain non-whitespace text.
The parent remains responsible for acceptance. Each child must belong directly to this session
and have completed its latest revision successfully.
A `SendMessage` resume invalidates its previous answer. Background answers must match
their completion notification. A child that reports through `SubagentHandback` instead
delivers its latest hand-back message when its background notification or foreground
tool result matches the complete native `SubagentHandback` pointer sentence for its agent ID.
Invalid selections fail with a nonzero exit status.

The launcher relays native stream-json output as it arrives. It holds back the latest root
text message and the result. A root message without a directive is released once later
output shows it is not the final answer. A root message with a directive is a barrier: every
later event is held until a newer root text message supersedes it or the session ends, since
only the last root text can be rewritten. When delivery later rejects the selection, a root
message already emitted is emitted again with the rejection text and a `ug_answer_delivery`
field marked `"replaces": true`. Text and JSON output are rendered after the
session exits. The final root text and result are rewritten, retaining usage, costs, stderr
and exit status. Partial events stay raw. The result's `ug_answer_delivery` field and session-local
`claude-answer-delivery-receipts.json` record selection receipts with hashes, without answer
bodies. An empty task-notification final turn keeps the root's earlier answer.

`--input-format stream-json` bypasses delivery and first-prompt routing so native control
responses and multi-turn input remain live. Interactive Claude and Codex also retain
normal answers. Hooks advertise selection only while the buffering launch's capability
marker exists next to the session-control file.

## Task ownership

Both workflows keep easy work in the root and delegate only when a child can own
a useful assignment. Split work only when the deliverables are independent or a
concrete risk needs independent verification. The agent-specific instructions
differ in how they divide discovery and the final answer:

- **Claude:** choose ownership before gathering evidence. Work beyond retained
  context and a bounded lookup goes to one native owner for the connected outcome;
  the root does not investigate in order to decide whether to delegate. The owner
  acquires the evidence and produces the answer or change with its checks, while
  the root owns acceptance and cross-owner decisions. Gaps return to the same owner
  for a focused amendment. For PR reviews, the root reviews directly if delegation
  is prohibited or unavailable. Otherwise it spawns at least one reviewer child,
  even for a small patch. Other tasks have no default reviewer stage.
  Each child brief repeats the no-recursive-teams and return-to-owner boundaries.
  Children never invoke the code-review skill, read files with Read, Grep and
  Glob, and run Bash only on literal paths.
- **Codex:** choose who will synthesize the final answer before delegating. When
  the root must deliver a delegated read-only investigation's answer, one owner
  acquires the complete evidence and the root synthesizes it. Implementation
  owners handle the complete edit, test, and fix loop.

Children return decisive evidence with compact citations and explicit unresolved
items. Keep ownership stable, batch substantive follow-ups, and use native completion
notifications or waits instead of status polling. Claude requests a complete corrected
answer from the same owner when the answer will be delivered whole; amendments remain
suitable for fragments that the parent integrates. See
[Claude answer delivery](#claude-answer-delivery) for selection and composition.

## Model selection

Separate role-model preferences are not used by the UG workflow. Existing
`.model-orchestrator.json` project preferences,
`$XDG_CONFIG_HOME/model-orchestrator/config.json` user preferences, and generated
custom Claude agents are left untouched. The bundled workflow uses the router's
model selection and requires no preference setup or locking.

## Attribution

Migrated from the Databricks `model-orchestrator` plugin by Arnav Singhvi. The base
workflow came from version 0.4.21 (source commit
`474b08e5809205d0aa9abbd059b82d5ab541ca92`); the Claude and Codex workflows now carry
separate refinements. Claude uses version 1.5.0; Codex uses version 1.3.0.
Originally adapted from
[donvito/codex-astra-luna-orchestrator](https://github.com/donvito/codex-astra-luna-orchestrator/tree/21710352ec201f8634874d8298e0eca694e298a8)
under Apache-2.0; see [LICENSE.upstream](LICENSE.upstream). UG changes add shared
routing-state checks and launch-scoped activation and Claude roles, and delegate
model selection to smart routing.
