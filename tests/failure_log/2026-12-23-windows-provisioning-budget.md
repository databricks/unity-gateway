- date: 2026-12-23
- test: `Windows provisioning helpers` CI job
- kind: pending investigation
- PR: #2678

Run 51462940944 exceeded the 25-second test-work budget at 26.5089 seconds,
although its provisioning assertions passed. The prior head ran the same job in
13.8114 seconds; its only subsequent change was to a macOS integration workflow.
The cause of the timing variation is unknown.

The diagnostics-only harness change captures bounded, correlated spawn-request and
exit timestamps for the child PowerShell invocations in the uninstall test, without
capturing commands, paths, output, or credentials. Retrieve the
`windows-provisioning-timings-<attempt>` artifact from the CI job. These observations
can distinguish an isolated slow child from latency spread across child calls or
other test phases; they do not determine why a child was slow. The native Windows
controlled-failure and privacy check is measured as test work, and its synthetic
report is uploaded separately as `windows-timing-self-test-<attempt>`.
