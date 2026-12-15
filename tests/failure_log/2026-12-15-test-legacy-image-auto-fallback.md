- date: 2026-12-15
- test: `tests/test_cloud.py::test_default_local_makes_a_legacy_image_launch_and_match_the_config`
- kind: change detector
- PR: #PENDING

The default launch now takes auto's fallback on a legacy image, so the line pins the fallback wording with the legacy probe's reported image version. Renamed to `test_auto_fallback_on_a_legacy_image_installs_and_matches_the_config`; the FakeCloud legacy payload now reports a version, as the real compatibility probe does.
