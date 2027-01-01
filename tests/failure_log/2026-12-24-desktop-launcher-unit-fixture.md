- date: 2026-12-24
- test: `tests/test_macos_ax_harness.py`
- kind: change detector
- PR: #2683

Eight lifecycle cases constructed MacApp with __new__ and never initialized the
new optional launcher prefix. Initialize the fixture's empty prefix, as the real
constructor does. Existing lifecycle, privacy and original-error assertions stay
unchanged. No native application behavior changes.
