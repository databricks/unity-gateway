- date: 2026-12-16
- test: Cowork desktop tasks · Staging Anthropic MPS · MCP web search (Windows)
- kind: third-party app defect
- PR: #2460

Run 49855701748 job 153627325261: onboarding-only staging legs left the VM cold, so the MCP
task's own submission booted it. Desktop's 30 s `sdk_install` RPC timed out on a slow guest,
its startup recovery quit and discarded the submitted task, and the harness timed out waiting
for readiness. Onboarding now boots the VM with its setup-only prompt and relaunches once on a
recognized native startup failure; functional tasks are never replayed. The native timeout
itself remains.
