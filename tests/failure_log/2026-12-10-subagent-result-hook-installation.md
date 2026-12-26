- date: 2026-12-10
- test: `tests/test_claude_poll_hold.py::test_enabling_installs_marker_hooks_and_disabling_removes_only_them`, `test_resync_from_another_interpreter_replaces_the_pinned_command`
- kind: change detector
- PR: #2288

Adding spawn-result hooks broke substring counts for `record-subagent` and a
count of all post-tool hooks that was intended to test only poll hooks. Count
exact command arguments, check uniqueness within each lifecycle event, and scope
the interpreter assertion to the poll matcher. User-hook preservation, removal
and command replacement remain required.
