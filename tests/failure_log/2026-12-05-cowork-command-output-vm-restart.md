- date: 2026-12-05
- test: macOS Cowork same-session `/smart-router logs` output snapshot
- kind: test bug
- PR: #2153

The PR identifies the affected run, not the independent repair PR.
[Run 47553363811](https://github.com/databricks/unity-gateway/actions/runs/47553363811/job/145777993186)
observed the native logs command receipt at 18:29:32.99, then failed its UI snapshot.
VM logs record a 60-second guest connection timeout and automatic workspace reinstall at
18:29:30; Desktop logs explicitly hide windows during quit cleanup. The direct command
output snapshot bypassed the completed-task restart handling already present in the harness.

After validating native command output and absence of inference, permit one original-task
reopen only when a new VM reinstall marker accompanies an exact unavailable-window/process
error. Preserve visible output checks and fail for another loss, wrong task, unrelated error,
invalid receipt or inference. Never replay the command. Covers initial and visibility-poll
snapshots for off/on/list/detail; native macOS restart validation remains pending.
