- date: 2026-12-30
- test: `tests/integration/test_ug_codex_desktop_windows.py::test_ug_codex_desktop_windows_session_commands`
- kind: test bug
- PR: #2683

Windows run 52811048883 at 3cd22def failed before the bundled CLI probe with the
fixed message `Desktop package discovery depth exceeded`. Only the 12-level guard
emits that message; this was not the containment, entry-limit or native-candidate
assertion. The approved named-case projection does not expose actual package depth
or paths. A real temporary filesystem with one valid native PE and an unrelated
synthetic 13-level dependency subtree reproduces the same assertion before repair.

Replace recursive walking and the shallow cutoff with iterative discovery. Every
file and directory consumes the unchanged 20,000-entry budget, so each descent is
bounded by the same budget without recursion or omitted subtrees. Keep resolved
root containment, refusal to follow symlinks/junctions, native PE validation,
complete-scan errors and exactly one native candidate. No partial result can pass
an unreadable or over-budget scan, even with a valid candidate present.

The nested regression now selects the valid runtime, rejects a second deep runtime
as ambiguous, and selects the deep runtime when it is the only candidate. Existing
depth-bound coverage now exercises the shared traversal budget; width-budget and
unreadable-subtree coverage use real files with a small component budget or an OS
permission-boundary replacement. No production, workflow or original Windows
scenario changed. Local checks do not establish native runtime, launcher or UIA
acceptance, and no native/CI run was performed for this repair.
