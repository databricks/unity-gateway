- date: 2026-12-03
- test: `tests/test_desktop_auth.py::test_long_dns_failure_does_not_trigger_login`
- kind: caught regression
- PR: #2041

All four cases failed before the fix: long Databricks CLI DNS diagnostics were
classified as expired authentication, triggering login in interactive contexts.
Classify the full redacted diagnostic instead of only its first 240 characters.
Coverage includes leading metadata warnings and mid-session refresh; a separate
case preserves credential redaction when a token contains a network marker.
