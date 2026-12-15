- date: 2026-12-15
- test: `tests/test_cloud.py::test_ug_version_spec_values`
- kind: change detector
- PR: #PENDING

The parse cases for `None` and `""` expected the old default kind `local`. The default `--ug-version` became `auto` (with `local` still accepted explicitly), so those cases now expect `auto` and a new explicit `auto` case was added.
