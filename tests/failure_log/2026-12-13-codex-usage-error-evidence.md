- date: 2026-12-13
- test: `tests/test_cuj_evidence.py::test_custom_main_accounting_preserves_non_json_errors`
- kind: test bug
- PR: #2247

The custom-main CUJ's accounting capture raised while parsing HTML or invalid
UTF-8 error responses, before it could save the response status and native usage.
Both offline regression cases reproduced the failure. The capture now retains
non-JSON responses as text while keeping successful JSON responses structured.
