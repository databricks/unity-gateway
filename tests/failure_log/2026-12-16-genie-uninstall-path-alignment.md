- date: 2026-12-16
- test: `tests/test_mdm_uninstall.py::test_uninstall_scripts_stay_aligned_with_ug_path_constants`
- kind: caught regression
- PR: #2414

Adding Genie as an MCP-only client introduced `~/.genie/config.toml` as a UG-managed
configuration location, but the macOS and Windows uninstall purge lists did not include it.
The path alignment test caught the omission in Linux CI shard 19/24. Both explicit purge
lists now include Genie’s config, and the path alignment test checks it against
`genie.config_path()`. Normal `ug revert` continues to remove only UG-owned entries.
