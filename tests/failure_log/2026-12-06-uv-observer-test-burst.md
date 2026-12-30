- date: 2026-12-06
- test: `test_manifest_network_evidence_keeps_transport_errors_without_content[bounded]`
- kind: test bug
- PR: #2167

PR run 47627316311, Windows job 146012020236, failed the newly added observer
test when one of 21 concurrent loopback fetches returned an error. The assertion
hid the transport evidence; this was introduced by the PR, not the original
setup-uv failure. The observer's request cap does not require concurrent sockets:
the original cap bug also dropped request 20's completion when run sequentially.
Issue the 21 real HTTP requests sequentially, retaining all 60 lifecycle and
privacy assertions, and expose the transport error code if the fixture fails.
This avoids an unnecessary connection burst without retries or longer timeouts.
