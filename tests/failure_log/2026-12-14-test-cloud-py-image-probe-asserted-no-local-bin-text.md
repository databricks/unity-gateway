- date: 2026-12-14
- test: `tests/test_cloud.py::test_image_keeps_the_image_ug_and_current_behaviour`
- kind: change detector
- PR: #2346

The test asserted that no image-mode probe command mentions `.local/bin` at all, which pinned the
absence of a PATH adjustment rather than the behavior it guarded: the probe must resolve the
image's ug, not a managed one. On a reused Sandbox, Debian's `~/.profile` puts `~/.local/bin` on
PATH once a managed ug exists, so image mode now strips that directory from the probe's PATH —
the command therefore names the directory while removing it. The assertion now requires the strip
in every image-mode probe command, and the test also gained a docstring.
