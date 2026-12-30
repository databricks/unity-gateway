- date: 2026-12-23
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_completes_a_gateway_turn`
- kind: test bug
- PR: #2677

Since ChatGPT 26.1218, harness-latest's four macOS Codex desktop journeys fail with "ChatGPT never
showed the Engineering onboarding choice". The app runs and finishes launching, but it is never
activated. Its WindowServer windows stay off screen and the AX tree has none for the whole wait.
The harness starts the executable directly, and the tree polling that waits for onboarding never
activates the app. If the app is still windowless 20 seconds into that wait, the harness now
activates it and has LaunchServices reopen it once. A reopen that resolves to another process
fails instead of driving it.

In harness-latest run 51465808919 on 26.1218.51550, all four journeys passed. Three had no AX
window until the reveal at 21-25 seconds, and a window appeared 1-7 seconds later. In the fourth,
a window appeared on its own at 5 seconds, so the failure is a launch race.
