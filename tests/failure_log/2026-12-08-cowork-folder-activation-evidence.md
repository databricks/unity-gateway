- date: 2026-12-08
- test: `scripts/cowork-inference/test-task.ps1 -Capability file`
- kind: pending investigation
- PR: #2225

Scheduled main CI [48058495035](https://github.com/databricks/unity-gateway/actions/runs/48058495035/job/147450295314)
failed before submission waiting for the Windows native folder picker. Artifact
`cowork-inference-staging-file` (16168095327) shows the unchanged new-task page
after folder-button activation and no picker in the desktop snapshot. It does
not distinguish input delivered to another foreground window from an app/menu
transition that never completed. Open PR 1845 covers navigation after a picker
appears, not this earlier boundary.

Diagnostics only: `file/folder-activation.jsonl` in the same artifact records up
to four observations around the existing folder-button/menu-choice activations,
including UTC time, CI identity, foreground/control process IDs, control readiness
and supported native patterns. It records no control text, prompts or window
titles. Missing control observations retain the foreground metadata and exception
type; capture failures preserve the original test failure. Assertions, clicks,
deadlines, retries and product behavior are unchanged. A before/after observation
does not establish native delivery or a successful UI transition.

The existing Windows diagnostics self-check uses a real WinForms control and
UI Automation, checks serialized metadata and its allowlist, and exercises
unavailable controls and a failed write. A child PowerShell process with a
different event revision verifies actual checkout attribution. Native Git lookup
selects one executable when Windows exposes several Git installations.
Linux cannot execute this native check; Windows CI is required. No README edits
or monkey-patch tests.
