- date: 2026-12-12
- test: `Integration / Cowork desktop tasks · macOS · Databricks Hosted · mcp`
- kind: test bug
- PR: #2299

Run https://github.com/databricks/unity-gateway/actions/runs/48924375951
(attempt 1, commit `25071ad745117f563e60baf77873aab0a03506b8`) parked the `web_search`
connector at 03:35:48 — exactly 20s after the routing-off step launched Desktop at
03:35:28, matching the `ug mcp-proxy` relay's 20s shared-backend startup deadline.
This timing is consistent with a backend startup timeout, but does not establish its
cause. Desktop logged `Connection closed` and parked the connector; its lazy retry
did not fire within the 300s connector deadline.

Fix: before each Desktop launch in an MCP lane, `warm_shared_backend` sends one MCP
`initialize` through the profile's own connector command. The first implementation
closed stdin before receiving a reply; the checker now keeps it open for a bounded
JSON-RPC response. A failed warm-up is
evidence-only (`mcp-warmup.json`) and never fails the launch. Residual failures keep
the connector-trace capture from this PR; the trace window now starts at the shared
Desktop launch (persisted through the saved session) instead of the mcp step, so
launch-time proxy sessions are retained, and a missing proxy trace root is reported
explicitly. Socket and endpoint metadata can establish whether the warmed backend is
also connected to a Desktop descendant; unavailable process evidence is not a match.
The original failure's cause and Desktop's lazy-retry trigger remain unproven.
