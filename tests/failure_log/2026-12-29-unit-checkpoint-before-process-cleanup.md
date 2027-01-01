- date: 2026-12-29
- test: `tests/test_integration_contract.py::test_unit_shards_retain_failure_and_timeout_diagnostics`
- kind: pending investigation
- PR: #2683

Windows shard 23 in run 52448946494 remained active after both its internal
deadline and job ceiling, with final upload still pending. No artifact established
whether process creation, waiting, cleanup or runner stream handling stalled.
Another guessed timeout adjustment cannot identify the blocked function.

Replace the inline wrapper with one job-scoped worker using private file-backed
stdout/stderr and atomic status. Upload an independent validated checkpoint after
completion or sixty seconds. A file-status-only foreground gate returns the actual
pytest status or 124 at the unchanged absolute deadline. Always upload final
diagnostics and the ORIGINAL full coverage report before separate creation-identity
checked cleanup and byte-preserving console replay. Checkpoint counts do not
replace coverage evidence. Selection, quarantine, environment, sixty-second stacks,
eight-minute deadline, nine-minute fallback and ten-minute job ceiling remain.

Real-process checks cover survival across independent launcher/status processes,
unchanged exit status and native/CRLF output, snapshot retention while cleanup is
still necessary, ownership refusal, complete validated lifecycle prefixes and
report preservation. No retries, skips, dependencies, service or raw-output
artifacts were added. Native Windows runner retention and the original hung
function remain unverified; constructors and host failure are not claimed bounded.
