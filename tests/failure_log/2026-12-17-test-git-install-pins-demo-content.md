- date: 2026-12-17
- test: `tests/test_smart_router_demo.py::test_git_install_pins_content_to_installed_commit`
- kind: caught regression
- PR: #2532

A direct Git install between releases failed demo preflight because its version had no release tag.
The demo now pins task content to the official Git commit recorded at installation, even after the branch moves.
