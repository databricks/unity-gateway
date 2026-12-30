- date: 2026-12-17
- test: `tests/native_claude/mod_tests/feedback-target.test.ts`
- kind: test bug
- PR: #2484

The expanded retained-preview case expected 121 characters because its
normalized prefix was counted as 26 characters rather than 27. The final
case checks readable normalized text, an upper bound of 120 Unicode code
points and an intact astral character at the rendered preview boundary.
The native component renderer produced the correct preview;
no runtime change or model call was needed.
