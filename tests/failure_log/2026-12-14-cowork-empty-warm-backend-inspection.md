- date: 2026-12-14
- test: `tests/test_macos_cowork_harness.py::test_mcp_retry_uses_connector_evidence_from_the_ready_launch_only[True-unavailable]`
- kind: test bug
- PR: #2378

The harness ran late `ps`/`lsof` inspection even when warm-up supplied no backend candidate.
Matching was impossible, but inspection could consume four seconds of the functional task's
deadline. The regression on `fceb5ad0` observed both commands on launch two despite an empty
`warmBackends` mapping.

Skip late inspection when the mapping is empty and retain `unavailable` late evidence. The
owned-launch cases assert no inspection for unavailable/timed-out warm-up, successful
functional submission, and an exact late PID/port match when a candidate exists. Product
configuration, functional assertions and deadlines are unchanged.
