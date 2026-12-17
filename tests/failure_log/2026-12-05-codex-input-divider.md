- date: 2026-12-05
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py` Codex startup cases and `completed_smart_routing_runs`
- kind: test bug
- PR: #2119

In harness-latest run 47435204301, Codex 0.174.0 reached its interactive prompt
but the shared footer detector rejected its new input divider. Seven cases failed
and eight errored during setup after waiting 150 seconds. Permit divider lines
between the prompt and model/directory footer, retaining the project check and all
completed-task and routing assertions. Component cases cover ordinary and routed
footers, a different project, shortcut text alone, and a missing footer; both valid
new layouts fail before the fix.
