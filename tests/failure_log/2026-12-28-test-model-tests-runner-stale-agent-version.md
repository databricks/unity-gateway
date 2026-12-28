- date: 2026-12-28
- test: `tests/test_model_tests_runner.py::test_a_working_model_passes_with_the_answering_model_unverified`
- kind: test bug
- PR: #2737

This test and up to 16 others that use the `launch` fixture failed in some full runs and passed
alone. `agent_version` is cached for the whole process, so a version read from another test's stub
`claude` stayed in use, and the runner refused to start because it was below ug's minimum. The
`launch` fixture now clears that cache when it puts its own stubs on `PATH`.
