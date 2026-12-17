- date: 2026-12-05
- test: `scripts/cowork-inference/test-task.ps1 -Capability routing`
- kind: pending investigation
- PR: #2125

Run 47466790883, attempt 1, job 145505561794 timed out after two children
completed and another produced only initial transcript records. Cause unresolved.
Windows failure artifacts now retain a bounded snapshot from the process query
already used before cleanup. No application execution is instrumented; no plugin,
hook or extension is installed. Process presence does not prove request dispatch.
