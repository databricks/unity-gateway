- date: 2026-12-16
- test: `ci.yml` job `Integration / E2E CUJs · CUJ 2 · MPS and named MCP` (setup-test-tools Databricks CLI download)
- kind: test bug
- PR: pending

Scheduled run 49880839026 (main, `f8cc0f3d3`) failed before any test ran: the `databricks/setup-cli`
release download on Linux received 0 bytes until `max-time = 120` ended it with
`curl: (28) Operation timed out after 120001 milliseconds with 0 bytes received`. The shared
`.curlrc` set `retry = 3` but `retry-max-time = 60`, and curl makes no retries once that much time
has passed, so the one stalled attempt used up the whole retry budget. Both the Linux/macOS and
Windows `.curlrc` now abort a stalled transfer after 30 seconds below 1 KiB/s
(`speed-limit`/`speed-time`) and allow 180 seconds of retries, so a stall gets retried.
