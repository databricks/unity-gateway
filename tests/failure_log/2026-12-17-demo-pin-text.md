- date: 2026-12-17
- test: `tests/test_smart_router_demo.py::test_installed_source_verifies_release_tag_commit`
- kind: caught regression
- PR: pending

New demo subprocesses expected decoded stdout but did not request text mode. Explicit text mode now uses the shared cross-platform UTF-8 defaults for git output, probes and verifier results.
