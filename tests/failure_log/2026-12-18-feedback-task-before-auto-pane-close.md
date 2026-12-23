- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::new-text replacement captures its task before the previous Auto pane finishes closing`
- kind: caught regression
- PR: #2484

The first pane-cleanup candidate waited for the old Auto pane before preparing the
replacement target. A new-text report started on task B then selected task C if C
arrived during that wait. The regression failed on that unpublished candidate.
Replacement preparation now captures the task before awaiting pane closure;
placement still waits for the old pane, and superseded preparation preserves its
successor. Empty replacements continue to retain the old report's task.
