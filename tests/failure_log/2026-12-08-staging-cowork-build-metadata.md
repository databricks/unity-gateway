- date: 2026-12-08
- test: `tests/test_integration_contract.py::test_staging_cowork_build_isolation_uses_transferred_windows_wheels`
- kind: test bug
- PR: #2234

Scheduled main run 48115588642 failed in Windows staging skill job 147652210845
and MCP job 147652210924 before native tests. The cached runtime skipped runtime
dependency installation, but isolated checkout builds still downloaded Hatchling
and uv-dynamic-versioning wheel metadata from the internal PyPI proxy. Both
requests exhausted pip's existing retries with 15-second read timeouts.

Transfer Windows build wheels from the existing protected Linux producer, as for
macOS, and use no-index/find-links only for the cached staging checkout install.
All three staging legs share the fix. Ordinary uncached Windows installation
retains its existing package resolution; macOS keeps its existing wheel artifact.
Build isolation, runtime dependency pins, errors and test assertions remain.
No product code, retry limits or timeouts change. The proxy's internal cause is
outside this repository; cold Linux wheel acquisition still needs proxy availability.
