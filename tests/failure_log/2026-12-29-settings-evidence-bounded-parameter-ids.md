- date: 2026-12-29
- test: `tests/test_codex_desktop_evidence.py::test_settings_failure_bounds_missing_invalid_and_oversized_files`
- kind: test bug
- PR: #2683

Windows shard 23 in run 52455735944 captured setup and teardown ValueErrors:
the default ID for the oversized bytes fixture was 1,048,577 characters. Pytest
copies the node ID into `PYTEST_CURRENT_TEST`, exceeding Windows' 32,767-character
environment-variable limit before the test call. This was not a settings parser
assertion failure and does not establish the earlier artifactless hang's cause.

Give the existing cases stable IDs `missing`, `invalid`, and `oversized`. Preserve
the complete 1,048,577-byte input, every parsed/byte/privacy assertion, and all
production/helper/harness guards. Verify actual collected IDs are bounded; no
implementation-mirroring test or output normalization is needed.
