- date: 2026-12-16
- test: `tests/integration/utils/traffic_ledger.py::finish_lane` (`Integration / Codex desktop inference · Windows`, step "Build and validate observed desktop model ledger")
- kind: test bug
- PR: #2458

In scheduled run 49880839026 (job 153715902314) the Databricks CLI download stalled (the curl 28
fixed in `2026-12-16-cli-download-stall.md`), so no test ran and `$RUNNER_TEMP/ug-integration`
was never created. The ledger step then crashed with `FileNotFoundError` writing
`model-ledger.json`, which hid the setup failure. `finish_lane` now creates the output directory,
so the lane reports `no case ledgers found` and still writes an empty ledger.
