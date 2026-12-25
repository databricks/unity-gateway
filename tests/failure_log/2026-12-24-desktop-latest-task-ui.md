- date: 2026-12-24
- test: `tests/test_macos_ax_harness.py::test_wait_for_text_still_fails_at_original_deadline_after_scroll`
- kind: pending investigation
- PR: #2683

Fresh native evidence proved that the off-phase parent and child both completed
with the exact expected answer. The captured AX tree had no answer node and did
contain a `Scroll to bottom` button. The precise presentation cause remains unknown.

Command-journey task waits now use that visible app control before continuing to
require the same exact AX text. Only this journey opts into scrolling. The original
300-second deadline, task sends and native completion/routing assertions remain.
No native transcript can substitute for the UI result.

Component checks exercise the real wait loop with a simulated AX boundary. They
verify opt-in behavior, no scrolling after the result is visible, no action without
the button, and unchanged failure when the expected text never appears. Actual
native validation must still establish whether navigation resolves the failure.
