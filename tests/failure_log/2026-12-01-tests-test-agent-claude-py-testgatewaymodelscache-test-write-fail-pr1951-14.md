- date: 2026-12-01
- test: `tests/test_agent_claude.py::TestGatewayModelsCache::test_write_failure_blocks_launch_without_replacing_cache`
- kind: change detector
- PR: #1951

Windows CI job 142970683168 exposed an injection at `os.replace` after main moved atomic replacement to `config_io.replace_file`; the test now injects at that cross-platform boundary while retaining the failed-write and preserved-cache assertions.
