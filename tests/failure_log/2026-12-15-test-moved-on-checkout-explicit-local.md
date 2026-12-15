- date: 2026-12-15
- test: `tests/test_cloud.py::test_non_editable_install_from_a_moved_on_checkout_is_not_guessed`
- kind: change detector
- PR: #PENDING

The test relied on the old default `local` refusing before any Sandbox was created. It now passes `--ug-version local`, since `auto` resolves its fallback plan only after probing the Sandbox image's ug.
