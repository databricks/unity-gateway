- date: 2026-12-07
- test: `Integration / Cowork desktop tasks · macOS · Databricks Hosted · skill`
- kind: pending investigation
- PR: #2178

Main run https://github.com/databricks/unity-gateway/actions/runs/47723493738/job/146316417233
(attempt 1, commit `9d1f72af075c2dc4bcbc23854014dcc090a7adca`) completed initial
inference, then cleanup failed: SIGTERM was denied for live process group 15153.
The skill task had not begun. The artifact also records a screenshot timeout;
it does not identify the live group member, so that timeout is not an established cause.

Diagnostics only: on cleanup failure, `cleanup-processes.json` in the existing
`cowork-inference-macos-<source>-<capability>` artifact records the probe group,
runner UID, timestamp and up to 32 members' PID/PPID, effective/real UIDs, state,
and allowlisted helper names. Other executable names become `other`; paths,
arguments and environments are omitted. Malformed rows are counted without dropping
valid process records. The artifact's run/job/attempt identifies
the capture. An inspection failure records its exception type. Signal behavior,
cleanup failure, task assertions and deadlines are unchanged.

The next occurrence can distinguish a surviving helper, a different-UID process,
and a group that disappeared before the snapshot. This does not repair the flake.
All macOS capabilities/providers share this cleanup; Windows uses separate cleanup.
Pure privacy/bounds checks and real POSIX cleanup-refusal subprocess tests cover
artifact retention for inference and skill, with the original failure preserved.
Native macOS permission denial is not forced locally. No README edits or new monkeypatch tests.
