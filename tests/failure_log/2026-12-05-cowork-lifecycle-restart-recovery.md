- date: 2026-12-05
- test: macOS Cowork input, submission and observation across VM reinstall
- kind: test bug
- PR: #2153

The PR identifies the originating CI run, not this broader repair PR. Run 47553363811
proved a guest connection timeout automatically quit Desktop while native command output
was already persisted. The narrow command-output repair is tracked separately in #2155.
Other direct UI stages could encounter the same independently recorded restart.

Share deadline/marker-qualified recovery across safe UI observations and preparation.
Keep Start/Send single-shot and reconcile original native evidence after uncertain delivery.
Restore exact input, model and task context before submission; unknown initial context and
missing results fail. Retry only read/navigation work during a fresh-marker recovery episode within the original
budget. Existing pending-task and pre-submission deadline regressions now exercise the new
contract while retaining unrelated-error, no-marker, privacy and missing-context failures.
Linux fault injection is separate from outstanding native macOS verification.

First-head validation in run 47561248698/job 145802951947 exposed a related regression:
the initial snapshot briefly showed New task before gateway onboarding changed to Welcome
to Claude / Continue. The broadened initial navigation accepted that early page while the
previous harness required Continue. Restore the mandatory successful onboarding gate;
a marker alone cannot bypass it. Delayed-transition component cases reproduce the boundary.
Folder tests distinguish a confirmed Allow followed by snapshot loss from ambiguous Allow
delivery; a stale selected basename cannot replace permission evidence.

Review also found a pre-Start marker could remain new after successful input verification,
falsely classifying the original post-Start page as unknown. Shared final-readiness verification
now acknowledges only the stable marker checkpoint whose full draft and context were observed;
markers arriving during verification recover instead. Inference retains bounded read-only
retries for unmarked native timeouts, and MCP permission observation uses the same known-page
recovery rather than silently swallowing a restart failure.

The initial folder-state read retains the existing bounded observation wait: an unmarked
Accessibility timeout retries only that read under the owner deadline, without repeating Allow.
Wrong-folder coverage traverses usable native picker controls and rejects an unexpected
full path before any permission grant or task input.

MCP permission polling also preserves its original read-error boundary: generic unmarked
Accessibility read errors retry on the next bounded task poll, while failures restoring a
known task after a confirmed restart propagate. No permission action is replayed by recovery.

Command output recovery retains its original fixed probe allowance after the local receipt:
a 15-second render-poll window cannot cap a recorded roughly one-minute VM relaunch. The
render window begins after the initial ready snapshot and is not renewed by later recovery.
Fake-clock cases cover 61-second reopening, fixed outer-budget expiry and no render renewal.

First task-page adoption also requires a stable restart checkpoint across the snapshot. A
marker arriving during an early or final first-identity read leaves the page unidentified;
original nonce-backed task evidence can still be inspected, but the UI assertion fails.
Successful Start cannot accept an older matching inference response after this identity race.

A retained Allow receipt does not make a stale folder popup sufficient readiness proof.
Folder selection now waits for a visible permission prompt or a dialog-free enabled composer
with the selected folder, clicking at most once per actual reselection. Delayed re-prompts
and a stuck dialog are covered. Unknown task context preserves available original execution
evidence and fails explicitly before another pending poll, rather than waiting to time out.

An intact draft does not prove the selected model survived a restart. New-task preflight
uses the existing recovered preparation to restore the expected model before acknowledging
the event and submitting. An uncertain native Allow result fails closed immediately, even
if the dialog remains or reappears; permission delivery is never replayed to infer success.

Inference preserves all of the original bounded native snapshot-read retries, including
generic unmarked RuntimeErrors; context and recovery-navigation failures remain terminal.
A reopen episode uses the existing 120-second VM grace capped by its original owner deadline,
without renewal for new markers. This supports the observed 61-second relaunch while bounding
a permanently unavailable desktop and retaining its native error as the failure cause.

Command receipt polling starts its original 60-second window after the single dispatch
attempt; dispatch and polling both retain the original outer deadline. A 20-second Send
with receipt at 70 seconds succeeds under a 200-second owner, while a 50-second owner fails.
Native PID reads bracket draft verification; a PID-only replacement without a new VM marker
fails closed before Send rather than returning a process unbound to the verified snapshot.
