- date: 2026-12-09
- test: Windows Codex desktop and Claude journey setup
- kind: test bug
- PR: #2254

Jobs 148320567667 and 148320693241 in run 48308778317 failed before tests:
databricks/setup-cli's release installer could not find unzip and exited 127.
The same failure occurred on the superseded parent head in job 148318217912.
Other Windows instances succeeded with identical action and CLI versions; the
logs do not distinguish an absent executable from a missing PATH entry.

The shared setup-test-tools action now uses PowerShell Expand-Archive on
Windows and starts the installed CLI to verify extraction. It downloads the
same first-party release, with the same version pin and bounded curl settings,
and verifies its SHA-256 against the release checksum list before extraction.
Linux/macOS retain the pinned upstream setup action. Existing Windows PATH
exposure remains intact. No ambient unzip or additional package is needed.

Coverage: all Windows callers of setup-test-tools, including shared live steps,
headless runs, Cowork and Codex desktop setup, receive the same correction.
Workflow contracts preserve the native extractor and executable verification.
Real Windows download, extraction and executable startup require native CI;
the local Linux host has no PowerShell. No model tasks or test assertions change.
