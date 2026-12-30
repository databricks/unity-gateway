- date: 2026-12-22
- test: `tests/test_codex_launch.py::test_new_chat_keeps_added_directory_only_in_the_launch_workspace`
- kind: caught regression
- PR: #2648

The launcher applied extra roots only to the first thread. Preserve them on
fresh starts in the same workspace without replaying launch permissions or
changing explicit roots, later resumes or forks.
