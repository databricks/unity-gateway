- date: 2026-12-12
- test: `Integration / Cowork desktop tasks · macOS · Databricks Hosted · mcp`
- kind: test bug
- PR: #2299

Run https://github.com/databricks/unity-gateway/actions/runs/48924375951
(attempt 1, commit `25071ad745117f563e60baf77873aab0a03506b8`) parked the `web_search`
connector at 03:35:48 — exactly 20s after the routing-off step launched Desktop at
03:35:28, matching the `ug mcp-proxy` relay's 20s shared-backend startup deadline.
The relay's first backend spawn raced the Cowork VM download/boot that started in the
same second; the relay exited, Desktop logged `Connection closed` and parked the
connector, and Desktop's lazy retry never fired within the 300s connector deadline.
Inference passed in the same probe, so the desktop and gateway were healthy.

Fix: before each Desktop launch in an MCP lane, `warm_shared_backend` sends one MCP
`initialize` through the profile's own connector command (via the existing
`mcp-connect-check.py`; the checker closes stdin after sending it, so a recorded
initialize reply is best-effort evidence — the warm-up only needs the backend to
start) so the shared backend is already running — and the interpreter cache warm —
before the VM contention begins. A failed warm-up is
evidence-only (`mcp-warmup.json`) and never fails the launch. Residual failures keep
the connector-trace capture from this PR; the trace window now starts at the shared
Desktop launch (persisted through the saved session) instead of the mcp step, so
launch-time proxy sessions are retained, and a missing proxy trace root is reported
explicitly. Desktop's lazy-retry trigger remains unobserved; a recurrence with a warm
backend and a clean trace would point there.
