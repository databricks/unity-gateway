- date: 2026-12-15
- test: `tests/test_cloud.py::test_index_install_of_a_final_release_installs_the_official_tag`
- kind: change detector
- PR: #PENDING

The launch with no option now runs `auto`'s fallback, so the printed line is `(installed: the image's ug 0.2.1 predates ug cloud)` instead of `(installed to match your local ug)`. The install itself is unchanged.
