- date: 2026-12-10
- test: macOS Cowork same-session Smart Router commands
- kind: test bug
- PR: #2274

Shared-process runs installed the routing plugin after Desktop had initialized its
command catalog. Passing isolated runs tokenized `/smart-router` in the composer;
shared runs retained literal text and never dispatched a native command, including
with mouse, Return, and Accessibility submission. The public setup command requires
quitting and reopening Desktop after installation.

Initialize the native account through onboarding, install the routing plugin through
`ug cowork-smart-routing on`, and close Desktop before the first VM warm-up. Subsequent
checks share the reopened Desktop and VM. Routing must be enabled during this setup:
configuring it off omits the command from the generated plugin. Preserve native receipts, visible output,
no-inference assertions, and one submission. Run 48473436610 confirmed that this
setup makes Desktop recognize and tokenize the command, but its pointer click still
did not dispatch a native message. Submit with Return while the composer retains
keyboard focus, after checking that Send is enabled. Run 48475314735, Hosted job
148909619084, passed every capability, same-session off/on and routing-log checks,
and final shutdown with one successful VM startup.
