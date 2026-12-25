- date: 2026-12-24
- test: `tests/test_codex_desktop_controls.py::test_only_stdio_session_invocations_are_intercepted`
- kind: caught regression
- PR: #2683

Pinned macOS process evidence places global config options before app-server.
The adapter required app-server as its first argument and passed that valid
session shape through without controls. Five regression cases reproduced this
classification failure. Reuse the shared Codex option parser to find the actual
command, preserving argument values and utility/non-stdio passthrough. Native
adapter startup and the complete command journey still require runner proof.
