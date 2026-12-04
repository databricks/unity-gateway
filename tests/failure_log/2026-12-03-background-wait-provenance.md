- date: 2026-12-03
- test: native headless inspection with a 70-second Bash operation
- kind: caught regression
- PR: #2037

Native Claude wraps plugin prompts before `turn.start`. Comparing that text with
the submitted text missed the inspection, so neither bound applied. Bind the turn
to the plugin's authenticated prompt append; cover wrapping and a person copying
the same text without inheriting the automatic limit.
