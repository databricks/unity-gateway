- date: 2026-12-18
- test: `tests/integration/test_ug_configure_managed_models.py::test_managed_fixture_claude_smart_routing_banner` and 21 other managed/cujs Claude lanes
- kind: third-party app defect
- PR: pending

Claude Code 2.1.353 renamed the workspace-trust dialog header from "Accessing workspace:" to
"Trust this folder?" (CI run 50398361083). `AgentTerminal.boot` no longer recognized the
dialog; its prompt-ready check then matched the dialog's own `❯ No, exit` row and returned
early, so every Claude lane timed out waiting for typed input. The dialog's default selection
is still "No, exit", so accepting it blind would exit Claude. Fixed in the shared harness:
`claude_workspace_trust_dialog_shown` now matches both headers (requiring "No, exit" so
Codex's own "Trust this folder? ..." dialog stays distinct), and boot chooses
"Yes, I trust this folder" under either header. Covered by unit tests for the detector and a
pty-driven boot regression in `tests/test_integration_terminal_screen.py`.
