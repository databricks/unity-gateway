- date: 2026-12-15
- test: `tests/test_cloud.py::test_marker_for_another_commit_does_not_count_as_a_match`
- kind: change detector
- PR: #PENDING

The default launch now takes auto's fallback, so the printed line ends with `(installed: the image's ug 0.2.1 predates ug cloud)` instead of `(installed to match your local ug)`. The marker/reinstall behavior is unchanged.
