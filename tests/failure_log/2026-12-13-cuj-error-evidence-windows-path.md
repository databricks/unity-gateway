- date: 2026-12-13
- test: `tests/test_cuj_evidence.py::test_custom_main_accounting_preserves_non_json_errors`
- kind: test bug
- PR: #2247

Both error-body cases failed on Windows because the expected evidence key used
POSIX path separators. Build the expected relative path from the fixture so the
assertion retains the file identity and saved contents on each platform.
