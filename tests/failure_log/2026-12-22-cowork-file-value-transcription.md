- date: 2026-12-22
- test: `Integration / Cowork / Cowork desktop tasks · macOS · Databricks Hosted GPT`
- kind: provider response / adapter defect
- PR: #2645

Main CI run [51042646304, job 157595710214](https://github.com/databricks/unity-gateway/actions/runs/51042646304/job/157595710214)
failed after a successful Read and completed GPT-6 Luna reply. In
[artifact 17541325892](https://github.com/databricks/unity-gateway/actions/runs/51042646304/artifacts/17541325892),
`file/task.json` and the Read result in `file/session.jsonl` contain
`file-proof-c8dc-dcd8-4f63`, but the final answer repeats the last group as
`file-proof-c8dc-dcd8-4f63-4f63`. `file/result.json` records `workComplete: true`
and `Completed answer does not match the file`.

Use fresh six-character file values, as CLI file probes already do, in both native
platform generators. File and skill probes share this preparation; routing has no
file payload and MCP checks a URL. Exact completed-answer, successful Read/path/content,
skill and model assertions remain unchanged. No task is retried. Regressions preserve
rejection of the observed repeated suffix and corrupted short answers at the shared
evaluation boundary. The existing isolated real-process preparation check requires a
short value and retains both HOME and USERPROFILE isolation. Short inputs mitigate transcription errors; they do not repair the provider
or guarantee perfect model copying. Native Desktop validation is left to CI.
