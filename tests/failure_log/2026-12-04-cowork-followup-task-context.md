- date: 2026-12-04
- test: macOS Cowork routing-on same-task `/smart-router logs` follow-up
- kind: test bug
- PR: #2113

The PR reference identifies the original [failing job](https://github.com/databricks/unity-gateway/actions/runs/47433598790/job/145393665456).
The native file task and routing off/on phases completed. Desktop quit and relaunched
on its new-task page before the next logs command. Both that composer and the original
task's composer have the same Accessibility label, so the harness typed into the new
task and then waited for a Send message button that was absent there.

Bind follow-ups to the original task page captured while its initial task runs. If
Desktop has returned home, open that task through its visible Recents entry and wait
for its page before typing once. Native command/transcript identity, hidden-file,
parent/child model, routing and logs-output checks remain unchanged. Component checks
cover the already-open task, returning from home or another task, collapsed sidebars,
transient Accessibility failures, and missing or ambiguous Recents without typing.
Initial macOS prompts also require the new-task page. Fresh macOS validation remains pending. The reason Desktop restarted is unknown.
