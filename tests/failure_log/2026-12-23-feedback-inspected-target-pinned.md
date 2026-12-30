- date: 2026-12-23
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::a prompt observed during history lookup keeps the inspected feedback target`
- kind: caught regression
- PR: #2484

On `a214e856`, a prompt that arrived during the initial history inspection replaced
the inspected task, so the report targeted work that started after it. That broke
the rule that a report keeps the task it started with, and it reverses the
2026-12-18 initial-history-observation choice. The report now pins the inspected
message and the preview built from the inspected prompt. The newer prompt only
drives the earlier-task notice.
