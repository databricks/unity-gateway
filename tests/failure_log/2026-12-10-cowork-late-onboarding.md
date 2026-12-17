- date: 2026-12-10
- test: macOS Cowork desktop tasks
- kind: test bug
- PR: #2273

Native job 148864041317 exposed a transient task screen before gateway onboarding loaded.
The harness then waited for navigation while the app required Continue. Handle visible
onboarding during navigation too. Get started may follow Continue and lead directly to
the task screen. Component cases cover both screen orders and delayed onboarding, and
require the complete task screen before proceeding.
