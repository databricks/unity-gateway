- date: 2026-12-05
- test: `scripts/cowork-inference/macos/terminal.py --capability routing-on`
- kind: test bug
- PR: #2135

Scheduled run 47523755089, job 145685616431 completed the routed task and its
routing-disabled follow-up, then rejected `/smart-router logs --id 5e35a424`.
The native transcript recorded successful local-command output, but its selected
model's `[1m]` context hint was escaped as `&#91;1m&#93;` in Markdown. The harness
compared the raw model ID against the encoded output even though Desktop showed
the literal model ID.

Decode HTML entities before the shared macOS local-command output comparison.
Keep exact command matching, visible-output and no-inference assertions intact.
Component regressions cover both native transcript formats, context hints and
model punctuation, plus wrong-model and unexpected-inference rejection. Windows
does not use this local-command comparison. Native Desktop validation is separate
from these component checks.
