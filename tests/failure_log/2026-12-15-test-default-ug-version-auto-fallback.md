- date: 2026-12-15
- test: `tests/test_cloud.py::test_default_ug_version_is_local_and_installs_the_official_commit`
- kind: change detector
- PR: #PENDING

The test pinned the old default `local`: the launch with no option installed this machine's commit and printed `(installed to match your local ug)`. The default became `auto`: with the FakeCloud image ug unable to report its config, the same install now runs as auto's fallback and the line names the image's ug it replaced. Renamed to `test_auto_with_an_old_image_ug_falls_back_to_this_machines_build`.
