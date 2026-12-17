- date: 2026-12-05
- test: macOS Cowork routing-on follow-up (Databricks Hosted file leg)
- kind: test bug
- PR: #2139

[Run 47503192376](https://github.com/databricks/unity-gateway/actions/runs/47503192376/job/145621652080)
passed the file task and recorded a passed same-session routing follow-up, but Desktop hid
its window when a 60-second VM connection timeout caused an automatic workspace reinstall.
The direct task snapshots failed outside the existing Desktop relaunch wait.

After a recorded VM reinstall, completed tasks with a known page may wait for Desktop and
reopen that page once before taking a snapshot. The transcript and routing-display checks
still run; no submitted task is replayed. Incomplete tasks and other errors still fail.
Native macOS validation of an actual restart remains outstanding.
