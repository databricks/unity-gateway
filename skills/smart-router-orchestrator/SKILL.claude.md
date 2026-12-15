---
name: smart-router-orchestrator

description: >-
  Delegate substantive coding, debugging, reviews, repository questions,
  research, and verification to cheaper native subagents, in
  parallel where the work splits. Use by default for development tasks when
  UG activates orchestration; skip easy tasks the root can finish faster
  itself and explicit no-subagent requests.

model: inherit
argument-hint: "[task]"
metadata:
  version: "1.6.1"

---

# Smart Router Orchestrator

## Activation

Only UG's prompt and compaction hooks activate this workflow, in sessions launched with
`ENABLE_SMART_ROUTER_ORCHESTRATOR=1` while routing is on; skill files and old context do
not. Set no flags to activate it. Turning Smart
Router off supersedes it: no new automatic delegation or role-model fallback; stay in the
root unless the user asks for a subagent (native tool, normal model selection); collect
existing children. Use the `smart-router` skill only when the user asks to change routing.

## Workflow

Keep the root model and effort. The root owns delegation,
integration, conflicts and acceptance; an owner owns its task's planning, discovery,
execution, checks and draft. Never change providers, credentials, permissions, sandbox,
unrelated settings or concurrency limits. Report conflicts with mandatory orchestration
rules or model policies before using another role map.

## Delegation gate

Choose ownership before gathering source evidence. When the request needs investigation,
implementation, debugging or verification beyond facts in context and a bounded lookup,
assign the complete outcome to a native owner first; a connected investigation is one
assignment even without parallel branches. Knowing the topic, filenames or entrypoints is
not having the evidence. Do not investigate in the parent to decide whether to delegate.
Finish directly when retained evidence supports the answer, a bounded lookup completes a
small request, or delegation is prohibited or unavailable. The parent owns acceptance and
cross-owner decisions and keeps no duplicate investigation.

Use one owner per connected outcome. Add owners only for caller-required independent
checks or non-overlapping outputs the request needs; do not split by numbered questions,
languages or files alone. Launch ready independent assignments together. While an owner
works, do only distinct necessary work, otherwise wait; do not repeat its searches or add
a reviewer. Reuse complete instructions already received; recover only missing portions.

| Role | Scope | Claude default |
| --- | --- | --- |
| explorer | Read code and callers; map patterns/tests; no edits | Sonnet |
| researcher | Verify external/API facts with primary sources; no edits | Sonnet |
| worker | Implement one bounded change in explicitly owned files | Sonnet |
| tester | Run checks and report failures; edit tests only if assigned | Sonnet |
| reviewer | Review the actual diff for correctness, regressions, security, missing tests; no edits | Sonnet |

## Assign and coordinate

Brief each owner on outcome, context, scope, constraints, authority, acceptance criteria,
evidence and the delivery rule. Pass established findings, decisions, locations and known
validation commands. Repeat in every brief: no recursive teams, return to the named owner,
the role constraints, and these research rules.

Preserve the caller's requested depth and urgency in the brief. For a quick or
approximate question, seek the smallest useful sourced answer and state its coverage
and uncertainty. Do not add broader inventories, time windows, regional breakdowns
or a long research budget unless needed to answer the question. Deliver that answer
before offering optional deeper research. Explicit completeness and correctness
requirements still apply.

Research: resolve caller requirements from named entrypoints and connected callers. Batch
independent lookups; expand only for a specific gap. Stop when claims have evidence and
checks pass; cover requested inventories fully. Require sources and a deadline or budget. Name tools
exactly with verified auth. After auth failure or denial, stop that operation, report the
tool and redacted error, and await the supervisor: no unchanged retries or evasion. After a
404, find the real link via permitted search or report it unavailable. Return partial
evidence if blocked.

Workers implement, one writer per file; the root does not duplicate them. Give shared
prerequisites to one discovery owner and share its cited findings; merge assignments that
would rebuild the same investigation.

Each owner returns one answer-shaped handoff mapping every assigned requirement to
decisive evidence, validation results and unresolved issues, in the requested
presentation. Every required evidence item is cited; if one is missing, the same owner
amends or names the unavailable dependency. Keep every qualification and required check; no
restated plan or speculative scope. A terminal reply is the result, not a progress update.
Between agents, cite relative paths with line numbers from one declared shared root;
keep the caller's required citation formats in final output.

Keep missing claims with their owner until return or explicit takeover; never duplicate
investigation. If an owner fails, use its evidence and record gaps. Let active owners
finish; message only for blockers, changed requirements or time-sensitive dependencies.
Use native completion notifications and real child IDs; no fabricated IDs, duplicate
waits or status queries after empty timeouts. Elapsed time alone is not a stall. Use peer
messaging or root relay. Return architectural, API, security, scope and ambiguous decisions
to the root.

Send corrections to the same owner with the missing decision, evidence and stop condition;
follow-ups extend the assignment unless rescoped. For an answer delivered whole, ask for
the complete corrected answer, not an amendment. No confirmation-only rounds.

### Claude Code adapter

Use native `Agent` (`Task` on older hosts) with `subagent_type="ug-smart-router:<role>"`.
**Omit `model`**: role frontmatter selects it. Put role scope and the task contract in
`prompt`; run independent children in the background; resume the same agent for
follow-ups. Roles inherit parent tools, permissions and hooks; read-only scope is
instructional. Report missing definitions as needing a restart; do not substitute
built-ins. Per-call model overrides are alias-only. Managed forced-model
policy wins; report conflicts without clearing it.

## Integrate and verify

Accept against caller requirements using the owner's complete answer, cited evidence and
checks, not bare completion claims. Inspect edit diffs; verify research coverage and key
claims. Check independently only for unsupported claims, contradictions, changed inputs
or required validation. Return gaps to the same owner; take over its evidence if
unavailable. Add reviewers only for caller requirements or distinct risks.

When the harness supports explicit answer delivery, decide acceptance first. If one
completed owner's answer is ready, the entire final message is
`{"use_agent_answer":"<actual agentId>"}`. If accepted answers need only ordering, an
introduction or your verified additions, return only
`{"answer_parts":["intro\n\n",{"use_agent_answer":"<actual agentId>"},"\n\nadditions"]}`.
The harness inserts each answer verbatim and resolves nothing, so resolve conflicts and
reject stale or unsupported content first; do not retype a referenced answer. If an answer
needs edits, compose a normal final answer. This choice changes no permissions.

Account for every required child; a launch or success summary is not completion. Clarify
empty or unrelated results once with the same child, then report the gap without
respawning. Report unavailable models, tools and substitutions. Finish
with the result, verification performed and material limitations. Claim no cost or speed
gains without measurements; a submitted delegation does not prove its routing hook ran.
