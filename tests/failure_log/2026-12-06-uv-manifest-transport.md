- date: 2026-12-06
- test: `Integration / Cowork desktop tasks · Staging Anthropic MPS · File read`
- kind: pending investigation
- PR: #2167

Run 47617484518, attempt 1, job 145980894191 failed in setup-uv after approximately
10.6 seconds fetching the version manifest. The pinned action discards the nested
transport cause and prints only `fetch failed`. The underlying DNS, connection,
or TLS failure cannot be classified from that evidence. The later missing quota
diagnostics directory is a consequence of setup not completing.

Diagnostics-only: the shared setup action observes Node's supported Undici
diagnostics channels for the manifest path. Downloadable GitHub job logs retain
`[uv-manifest]` JSON events with timing, request sequence, status and allowlisted
transport error codes. The job itself supplies run/job/attempt/commit identity.
No URLs, headers, body contents or error messages are logged. This uses a runtime
observer, not a replacement or patch of fetch. Setup outcomes, pins and retries
are unchanged. All callers of the shared setup action are covered, including both
Windows Cowork lanes; standalone security/review workflows do not use this action
and are outside this observed test-setup failure. Native action execution remains
to be verified in CI.
