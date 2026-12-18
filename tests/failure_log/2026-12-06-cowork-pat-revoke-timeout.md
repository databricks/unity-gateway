- date: 2026-12-06
- test: `tests/test_cowork_pat_diagnostics.py`
- kind: pending investigation
- PR: #2171

Follow-up investigation for [CI run 47660409960](https://github.com/databricks/unity-gateway/actions/runs/47660409960/job/146116522180).
macOS Anthropic MPS inference and file assertions passed, but PAT cleanup exceeded
its existing 45-second deadline after two attempts. The revocation helper matches
main exactly; the native child-completion fix does not touch it. No existing open
PR was found for this timeout. Its underlying cause is unresolved.

On a revocation worker timeout, the helper now saves a bounded Python stack beside
the token-id state as `cowork-pat-id.diagnostics.json`. A shared Windows, macOS,
and staging upload step retains only this file in `cowork-pat-revoke-*` artifacts,
not token state; existing evidence artifact layouts stay unchanged.
The next occurrence can distinguish bearer lookup, DNS/connect, response headers,
and response-body waits from function locations. Native stack internals remain
unavailable. Frames exclude paths, source, locals, thread names, and credentials.
Run/attempt IDs are digit-only or null. Collection failure preserves the original
cleanup failure, state file, deadline, and retry policy.

Real-thread tests cover bounded capture and privacy; an audit hook denies capture
without monkeypatching. A real local HTTP response that never finishes exercises
the unchanged 45-second deadline and artifact-writing path. This is diagnostics
only, not a proven fix for the timeout. No product behavior or rollout flag changes.

The latest harness workflow reproduced the same unresolved cleanup timeout in
[run 48419320537](https://github.com/databricks/unity-gateway/actions/runs/48419320537/job/148716339175)
on December 9: all native tasks passed, then revocation exceeded the deadline
after two attempts. The artifact contains no revocation stack. Following the
workflow split, the uploader and its contract now live in reusable `cowork.yml`,
covering Windows, macOS and staging callers without changing retries or deadlines.
