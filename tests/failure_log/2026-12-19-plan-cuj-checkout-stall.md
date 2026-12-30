- date: 2026-12-19
- test: `Integration / Plan E2E CUJs` (CI run 50423744046, job 155580249713)
- kind: pending investigation
- PR: #2577

The job exhausted its five-minute budget in the initial depth-1 Git fetch, before
CUJ discovery or any test ran. The fetch produced no output for 299 seconds;
four recent successful main planning jobs took 3–5 seconds total. The log cannot
distinguish a connection-phase stall from an established-transfer stall.
CI and reusable Integration now set a one-byte/second, 30-second low-speed
threshold so established-transfer stalls can reach checkout's existing retries.
This is a mitigation, not a confirmed root-cause fix: it does not cover a
connection-phase stall, and Git exposes no configurable HTTP connect timeout.
Retry counts, assertions and job deadlines are unchanged. Real Git loopback
regressions cover a healthy fetch and a stalled response, with the test interval
shortened to one second. A persistent outage still fails instead of being hidden.
