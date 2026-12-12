- date: 2026-12-10
- test: `cowork::macos::databricks::routing-on` (Assert Cowork global Smart Routing on, run 48463635573)
- kind: caught regression
- PR: #2276

A transient connect-phase stall (`connect_dns_tcp=9476ms+`) made Cowork's single
10 s route-validation attempt time out, and the cached timeout verdict turned
routing off for the whole session, so the native session produced no Smart Router
decision ("No real Smart Router decision for the native session"). `_validated()`
now runs one bounded retry when the verdict is a timeout before caching it, since
the hook's 60 s budget covers two attempts; a retry that also times out still
disables the session as before. The regression stalls the first loopback validation
request past the deadline and verifies the retry routes the native spawn, plus a
negative control that two timeouts keep the session disabled with exactly two requests.
