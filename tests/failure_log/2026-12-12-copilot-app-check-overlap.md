- date: 2026-12-12
- test: `tests/copilot_app_extension.test.mjs::host and proxy checks overlap with the relay's start, and the applied entry records their timing`
- kind: test bug
- PR: #2370

CI run 48967442920, job 150610382207 failed with `proxyMs 1499` after a requested
1,500 ms timer. A timer delay is not an exact elapsed-time lower bound, and the
same test's elapsed-time ceilings also depended on runner scheduling.

The existing child-process fixtures now wait for explicit release files. The test
requires both checks to start while the host result is withheld, completes the
proxy while the host is still pending, and verifies joining happens only after
host completion. Recorded durations must encompass each check's observed interval;
redirect application and the built-in call count remain mandatory. Product code,
retry behavior, and the existing failure deadlines are unchanged.
