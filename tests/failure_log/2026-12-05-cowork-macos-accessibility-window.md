- date: 2026-12-05
- test: `scripts/cowork-inference/macos/terminal.py --capability routing-on`
- kind: pending investigation
- PR: #2134

PR run 47523958593, job 145686261026 completed the routed task, then failed
with `Claude window is unavailable` during the same-session off command. A main
run, 47503192376, job 145621652080, reported the same error in the on phase.
The PR run's Desktop main process logged stalls of 2.862 and 2.453 seconds near
the error; the native Accessibility helper uses a two-second messaging timeout.
The existing error collapses an AX failure and a successful empty-window lookup,
and does not identify the UI operation. A timeout is plausible but unproven.

Record only the timestamp, bounded UI operation and native AX status when window
lookup fails, with a capped artifact in the phase's evidence directory. Preserve the
original failure and probe-stop behavior. These diagnostics do not change retries,
timeouts or assertions. Run 47527098577 captured a native empty-window lookup; native
AX-error capture remains unverified.
