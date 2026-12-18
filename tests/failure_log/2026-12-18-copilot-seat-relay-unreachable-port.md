- date: 2026-12-18
- test: `tests/copilot_app_seat_relay.test.mjs` — an unreachable gateway is a 502
- kind: test bug
- PR: pending

[Scheduled CI job 155129539728](https://github.com/databricks/unity-gateway/actions/runs/50293539826/job/155129539728) got HTTP 404 instead of a connection refusal. The test closed an ephemeral port and then connected to it, so a server from a concurrently running test file could take the port and answer. It now targets port 1, as the file's other refusal tests do; no unprivileged test server can bind it.
