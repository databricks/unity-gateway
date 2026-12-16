- date: 2026-12-16
- test: `tests/test_published_agent_config.py::TestRun::test_another_writer_keeps_its_file_and_the_rest_are_restored`
- kind: change detector
- PR: #2231

The test fixture supplies discovered models so the concurrent-writer scenario reaches its write.
