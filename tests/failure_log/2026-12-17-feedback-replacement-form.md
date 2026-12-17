- date: 2026-12-17
- test: `tests/native_claude/mod_tests/feedback-target.test.ts` — `a stale opening form cannot close its replacement report`
- kind: caught regression
- PR: #2484

At `ab40c7e`, completing a delayed form open after a session change closed a newer
report using the same pane. The opener now checks request ownership before
changing the pane. The component case preserves the replacement pane and its
outgoing task selector. Native reachability of this controlled ordering is unverified.
