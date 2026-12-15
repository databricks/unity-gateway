- date: 2026-12-11
- test: `tests/test_cloud.py::test_legacy_probe_reports_saved_workspace_and_tolerates_null`
- kind: change detector
- PR: #2346

The legacy probe now also reports the image ug's installed version, so `ug cloud` can print
`Sandbox ug <version> (from image)` for an image that predates `ug cloud-probe`. The test compared
the whole payload for equality; it now checks that `version` is the installed distribution's and
compares the remaining fields as before.
