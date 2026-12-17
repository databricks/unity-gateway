- date: 2026-12-07
- test: `Integration / Cowork desktop tasks · macOS · Anthropic MPS · skill`
- kind: test bug
- PR: #2185

Main run 47734957096, job 146352813618, failed during initial onboarding with
`Control disabled: Show sidebar` at 02:24:10 UTC. The final UI artifact shows
an enabled Hide sidebar button and the complete new-task screen. Two later main
runs passed on the same commit, 558b121a15580dd716a116713048687f8ace158e.

The native driver checks AXEnabled after finding the toggle. The shared UI
helper previously verified sidebar expansion only after AX invalid-element
(-25202); it now also verifies that postcondition after this exact disabled
toggle error. It requires a fresh enabled Hide sidebar AXButton and never
replays the press. Destination controls and task assertions remain mandatory.

Subprocess component cases reproduce the old failure in the UI helper,
onboarding, and new-task navigation. Disabled, missing-enabled and wrong-role
postconditions, other AX errors and other controls still fail. The external AX
driver is controlled; no imported functions are patched. This is component
coverage, not proof of native macOS recovery. All macOS provider/capability
lanes share the helper. Existing-task reopening uses the separate pointer
driver, which does not emit this AXEnabled error; Windows uses UIAutomation.
The exact native timing remains inferred from the error and final UI evidence.
