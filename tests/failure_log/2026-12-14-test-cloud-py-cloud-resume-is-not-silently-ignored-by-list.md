- date: 2026-12-14
- test: `tests/test_cloud.py::test_cloud_resume_is_not_silently_ignored_by_list`
- kind: change detector
- PR: #2400

Removed and replaced: the test pinned the old "only supported with claude or codex" message for the `--resume list` alias. The alias is now refused as an unknown option, which the parametrized refusal test covers.
