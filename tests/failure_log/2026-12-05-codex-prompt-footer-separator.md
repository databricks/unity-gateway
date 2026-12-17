- date: 2026-12-05
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py` Codex startup and shared journey fixture
- kind: test bug
- PR: #2121

Latest-agent CUJs on main (run 47435204301, job 145398585867) and related PR #2115
(run 47450358836, job 145450350822) both reported seven failures and eight setup
errors with Codex 0.174.0: the ready screen inserts a horizontal separator between
the prompt and model/directory footer, which the shared terminal driver rejected.
Require an input prompt and matching project footer separated by at most six blank
or ASCII/box-drawing border lines, without depending on a particular rule character
or width. Reject numbered choices, intervening text and different project names,
including names with the expected project as a suffix. Captured-screen regressions
retain the existing 0.156 layout; offline PTY checks retain hook review over a ready
screen with decoration. A fresh live latest-agent run remains required after this fix.
