- date: 2026-12-30
- test: `tests/integration/test_ug_codex_desktop_windows.py::test_ug_codex_desktop_windows_session_commands`
- kind: pending investigation
- PR: #2683

Windows lacked the full public-launcher session-command journey. Preparation now
retains the macOS journey's exact native command receipts and reports, actual logs
detail ID, on/off/on child calculations, parent model, strict saved settings and
separate-chat controls. It uses installed ug, the actual installed MSIX package,
and visible Windows setup/readiness/navigation. Existing Windows scenarios stay
unchanged. Functional reruns are disabled and subtest failures still fail the run.

Runtime discovery requires one native PE executable inside the package and refuses
links, incomplete/ambiguous inventories and scan limits. The optional public launcher
targets UIA at one exact-image visible GUI within its owned Windows job. Direct
launch retains its accessibility argument; the public CLI offers no GUI-argument
passthrough, so accessibility and visible navigation must be verified on Windows.
Local components cover discovery, ownership, launch failure cleanup and compatibility;
collection and source contracts do not establish live behavior. No production or CI
workflow changed. Publication and live Windows diagnosis remain parent-owned after
review and retention of the current macOS evidence. Final acceptance requires both
platforms to pass; protected-task routing and strict settings acceptance on macOS
remain unresolved. No live Windows command journey was run for this preparation.
