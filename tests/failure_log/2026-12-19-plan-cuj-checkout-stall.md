- date: 2026-12-19
- test: `Integration / Plan E2E CUJs` (CI run 50423744046, job 155580249713)
- kind: test bug
- PR: #2577

The job exhausted its five-minute budget in the initial depth-1 Git fetch, before
CUJ discovery or any test ran. The fetch produced no output for 299 seconds;
four recent successful main planning jobs took 3–5 seconds total. Git's default
unbounded HTTP stall prevented checkout's existing fetch retries from running.
CI and reusable Integration now set a one-byte/second, 60-second low-speed
threshold. Retry counts, assertions and job deadlines are unchanged. Real Git
loopback regressions cover a healthy fetch and a stalled response, with the test
interval shortened to one second. The remote connection's reason for stalling
is unknown; a persistent outage still fails instead of being hidden.
