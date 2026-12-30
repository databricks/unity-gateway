- date: 2026-12-30
- test: `tests/test_claude_header_mod.py::test_nonfixed_relay_configure_installs_only_managed_mods`, `::test_nonfixed_relay_new_policy_merges_parent_and_revert_removes_it`
- kind: test bug
- PR: #2566

Merging main failed both new tests with no change in the PR's own code: main now enables the
recipe mod through `appendPlugins` instead of `prependPlugins`, and the tests had been written
against the old placement. Updated the expected lists.
