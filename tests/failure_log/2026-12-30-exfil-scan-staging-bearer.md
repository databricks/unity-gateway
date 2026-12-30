- date: 2026-12-30
- test: `tests/test_security_scan.py::test_exfil_scan_recognizes_every_ci_secret`
- kind: caught regression
- PR: #2799

The new `STAGING_DATABRICKS_BEARER` workflow secret wasn't matched by the exfiltration scan's
secret pattern, so the scan would not have guarded it. The fix extends the pattern in
`.github/scripts/security-scan/exfil-scan.py`.
