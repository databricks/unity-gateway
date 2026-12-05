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
