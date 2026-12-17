- date: 2026-12-05
- test: `Cowork desktop tasks · macOS · Anthropic relay MPS · skill`
- kind: test bug
- PR: #2136

Run 47518874706, job 145670579957 failed during prerequisite onboarding at
12:20:26Z with `AXPress failed for Show sidebar: -25202` after accepting gateway
onboarding. The `cowork-inference-macos-anthropic-relay-skill` artifact's
`final-ui.json` already shows an enabled Hide sidebar button, Scheduled and the
new-task composer. `result.json` records the AX error and normal Desktop exit.
The previous run 47513216793 passed on the same commit 2a72ae2c6d.

The shared macOS UI helper now checks the sidebar-open postcondition after this
specific invalid-element error, without replaying the press. Onboarding and
new-task navigation retain their complete destination checks. Disabled/wrong-role
postconditions, other controls and other AX errors still fail. Component regressions
control only the native AX process boundary; native recovery remains unverified.
