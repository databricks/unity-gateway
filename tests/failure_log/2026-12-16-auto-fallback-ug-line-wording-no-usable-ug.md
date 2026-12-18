- date: 2026-12-16
- test: `tests/test_cloud.py::test_auto_falls_back_when_the_image_has_no_ug_at_all` and `::test_auto_falls_back_when_the_legacy_images_python3_lacks_ucode`
- kind: change detector
- PR: #2456

Both pinned the whole `Sandbox ug ... (installed: the image's ug unknown predates ug cloud)` line.
That wording is wrong for an image with no usable ug, which a custom `--image-uri` image can be, so
the line now ends `(installed: the image has no usable ug)` in that case. The tests now pin that
ending; the behavior they cover (the launch falls back to installing this machine's ug) is unchanged.
