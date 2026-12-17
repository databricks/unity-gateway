- date: 2026-12-17
- test: `tests/test_attachment_context_routing.py::TestPayloadDegradation::test_refusal_notice_is_launch_only_stderr_once_and_rewarns_after_a_fix`
- kind: change detector
- PR: #2475

The notice test asserted that a hook-side ownership refusal prints to stderr.
The routing calls run inside a live agent session whose TUI owns the terminal,
so stderr written from under the TUI corrupts its display: the refusal now
stays silent in-session and the launch surface — which runs before the TUI
starts — owns the notice through the shared readiness gate carrying its own
marker. The test was rewritten to pin the PTY first-prompt path writing nothing
at all and the launch warning once, re-warned after a permission fix.

The same commit's new coverage rides along here: the retired behavior flags'
`=1` maps a no-selector launch onto the default revision (every legacy value
and selector combination, with a notice suffix naming the default), the
cowork config's `policy_version` resolves from the same expanded revision as
its `revision` (a preset's policy layer never pairs with a leftover raw
export), the native verdict's instruction keys on the revision's prompt-route
capability (a first-prompt-hold-only `_v0` session keeps the no-spawning
instruction main ships), the resolver ownership check compares against a
`_current_uid` seam, and the CUJ preset journey drops its dead
`router_policies_v1` prompt-route branch and asserts no child sessions only
when the session carries no per-prompt route.
