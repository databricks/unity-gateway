# Desktop routing receipt after merging main

- test: `tests/test_codex_desktop_routing.py::test_native_route_preserves_task_and_parent`
- classification: caught regression

The shared router added CLI receipt context to Desktop child spawns after merging main. Desktop routing now preserves the original child task without adding that context.
