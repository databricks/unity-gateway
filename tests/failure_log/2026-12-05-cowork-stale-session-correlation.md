- date: 2026-12-05
- test: `scripts/cowork-inference/macos/terminal.py --capability routing-off`
- kind: test bug
- PR: #2138

Run 47529627959, job 145703771635 completed routing-on and same-task off/on,
then reported `Disabled routing produced a classifier decision` for a fresh
routing-off task. Artifact `cowork-inference-macos-databricks-file` shows that
`routing-off/result.json` selected the earlier routing-on session
`ca0d215a-e661-451c-9116-c166cbc6f163`. Both tasks used the same prompt and the
older transcript had been modified after the fresh task started.

Every prepared initial macOS and Windows file, skill, MCP and routing prompt now
has a fresh nonce prefix stored in `task.json` and typed into Desktop. Same-task
follow-ups retain their existing fresh nonce and embed the initial task prompt.
The shared reader matches the full native user prompt; file mtime remains only a
candidate filter. Native prompt timestamps and their formats are not required.
Component regressions reject an older different-nonce session despite its newer
mtime and retain fresh pending or completed sessions without prompt timestamps.
