- date: 2026-12-24
- test: `tests/test_claude_mod.py::test_launch_options_preserve_empty_and_absent_values`; `tests/test_claude_mod.py::test_launch_options_resolve_versions_without_mutating_input`; `tests/test_agent_claude.py::TestClaudeLaunch::test_v2_positional_prompt_uses_first_prompt_routing`
- kind: change detector
- PR: #2691

The Claude mod launch options gain `explicitEnable` (`1` when the launch passed
`--enable-smart-routing`, so the mod skips a saved OFF). The exact option dictionaries in this
test and in `test_launch_options_resolve_versions_without_mutating_input` compare every key, so each now
lists `"explicitEnable": ""`.
`test_v2_positional_prompt_uses_first_prompt_routing` pins every `launch_claude` keyword, so it now
expects `explicit_enable=False` for a launch without `--enable-smart-routing`.

`tests/native_claude/mod_tests/register.test.ts` also changed: the draft test that a pruning
stamp of a pre-timestamp `true` entry cannot resurrect an entry another window removed was
deleted, because pruning no longer stamps or touches `true` entries (they are refreshed only when
their conversation is resumed), so there is no race left to test. Pruning tests now wait for the
prune's own completion log instead of a fixed delay.

The draft test that a failed prune warns now asserts the opposite: a prune whose `keys` or `get`
call fails logs nothing and the restore is unchanged, because a build that lacks or denies
`store.keys` would otherwise warn on every routed launch with nothing the user can do.
