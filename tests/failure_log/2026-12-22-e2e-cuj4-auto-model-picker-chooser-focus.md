- date: 2026-12-22
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujAutoModelPicker::test_auto_preset_starts_on_managed_default_and_toggles_routing`
- kind: caught regression
- PR: #2652

The CUJ failed twice in scheduled-run job 157910833262 waiting for the Auto main-model
chooser's focused row ("TUI did not show the unchanged model" and, on the rerun, "the Auto
selector focused on the current main model"). Replaying the recorded terminal transcript
shows the chooser pane rendered its heading overlay ("Auto mode: Choose your main model
(currently …)") but never its Select option rows: native only honours a pane's focus request
while the composer is empty, idle, and dialog-free, so when the chooser opened after a
`/model` that had already settled (or right after an Escape-dismissed reopen), the focus
request was refused and the unfocused Select drew no rows. Earlier choosers in the same
session recovered only because an unrelated full redraw (a "Harmonizing…" spinner, a rotating
tip) coincided with native's deferred focus grant. The mod now re-issues the focus request on
a short bounded timer until `$.ui.panes()` reports the chooser pane holds the keyboard, so
the Select always draws its options; the fix is in `src/ucode/agents/claude_mods/register.ts`
(`openChooser`), with regression tests in `tests/native_claude/mod_tests/auto-static.test.ts`
covering both the refused-focus retry and the no-retry-when-focused negative control.
