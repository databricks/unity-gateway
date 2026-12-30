- date: 2026-12-26
- test: Cowork desktop tasks · macOS · Anthropic relay MPS / file read
- kind: pending investigation
- PR: #2701

[CI attempt 1](https://github.com/databricks/unity-gateway/actions/runs/51888948549/attempts/1)
failed `Assert Cowork file read` at commit `a84ddedb943db8b335f75763a54aafcdd193fff7`.
Inference passed, but the file task never submitted: the native Go to Folder sheet
remained open while the harness waited for Select Folder, Choose, or Open. The
[artifact](https://github.com/databricks/unity-gateway/actions/runs/51888948549/artifacts/17889326369)
contains the expected path and a selected suggestion, but no focus or confirmation-boundary
observations. Subsequent skill/MCP checks and a later unchanged-main run passed;
that does not establish the missed UI event or a fix.

Diagnostics only: retain `folder-before-confirm.json`, `folder-after-confirm.json`,
and `folder-picker-wait-finished.json` beside the existing `phase-timing.jsonl` in every
macOS provider's Cowork artifact. The snapshots contain path-match/focus, active-app,
Go to sheet, and outer-picker booleans, bounded counts, timestamps and CI identifiers.
Unreadable focus is null, and the final sample precedes the picker button click.
No path, prompt, native error text or credential is emitted. Compare the before/after
states to distinguish an unfocused path field, incomplete suggestion selection, and
an accepted keyboard command that leaves native navigation unfinished. These are
observations, not proof of AppKit key-event delivery.

The shared native-navigation branch covers initial macOS file tasks for hosted Claude,
Anthropic relay, GPT and OSS providers. An exact recent-folder selection bypasses it;
skill/MCP/routing tasks and Windows do not use this branch. Permissions, native Read,
file contents, completed-answer assertions, task submission and wait budgets are unchanged.
No task retry or recovery is added. Collection is best effort with a three-second limit
per snapshot; this added observation time can perturb native timing. Component checks
exercise artifact writing, privacy/bounds, capture failures and stop propagation without
monkeypatching. Native macOS sampling and the failed live transition remain unverified
until CI exercises them. README files are intentionally unchanged.
