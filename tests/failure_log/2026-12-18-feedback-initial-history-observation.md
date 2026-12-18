- date: 2026-12-18
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::a prompt observed during history lookup becomes the initial feedback target`
- kind: caught regression
- PR: #2484

A prompt arriving during initial history inspection lost its task ID and preview to the older inspected result. The report now prefers the observed prompt when inspection returns, then retains that target through later prompts. The controlled history gate checks both the displayed preview and the outgoing task selector.

Observed on Claude Code 2.1.325 with published source `5c3c47cb16ab528f542a308706829b6db27d1990`. These component checks use controlled engine boundaries and make no model or feedback-upload requests.
