- date: 2026-12-24
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_session_commands`
- kind: pending investigation
- PR: #2683

The real status turn did not invoke the native control tool. The existing app log
retained only its last twenty thousand characters, omitting startup/handoff and
registration evidence. Preserve only validated bounded adapter metadata from the
complete log, including escaped stderr records, while retaining the existing
ordinary log tail. Reject raw values, unknown fields and surrounding log text.
This is diagnostic capture; native invocation root cause remains unresolved.

Full-log capture later reported zero markers. Add read-only pinned-bundle
executable-selection references and sanitized live descendant process shape to
distinguish an unused override from bypassed dispatch or uncaptured child stderr.
Never export process argument values, environment or files outside the pinned
bundle. Native receipt assertions remain unchanged.

An early baseline failure then bypassed process capture. Keep a snapshot before
baseline and a failure-preserving finally snapshot, with completion marked
explicitly. Expand only the fixed runtime-override reference's following public
code context to 32 KiB to include selection helpers beyond its constant definition.
