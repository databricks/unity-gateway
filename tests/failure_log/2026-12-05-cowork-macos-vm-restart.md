- date: 2026-12-05
- test: macOS Cowork routing-on task (Databricks Hosted file leg)
- kind: test bug
- PR: #2123

In [run 47455227055](https://github.com/databricks/unity-gateway/actions/runs/47455227055/job/145466969173)
every routing phase passed, then the `/smart-router logs` follow-up timed out waiting for
the task page with `Claude process is unavailable`. Desktop's `cowork_vm_node.log` records
`Connection timeout after 60s` at 00:42:49 UTC and `Auto-reinstalling workspace after startup
failure` at 00:42:50, followed by `beforeQuit` in `main.log`, a 60-second
`cowork-vm-shutdown` and a self-relaunch at the same version (`for_update: false`) at 00:43:51.
This is not the updater restart fixed by #2118. The hosted Intel runner never completes the
VM's guest connection (the passing run 47460123744 shows the same unfinished waits); the
journey only fails when it outlives that 60-second timeout.

`wait_for` now extends its deadline, at most once by 120 seconds, when a VM-restart marker
appears that no earlier wait in the probe handled, so the caller resumes on the relaunched
app. Waits without that marker keep their deadlines. No task
is replayed; assertions are unchanged.
