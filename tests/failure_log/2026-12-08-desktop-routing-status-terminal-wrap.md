- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_enabled_but_missing_hook_status_offers_recovery`
- kind: test bug
- PR: #2231

The status output assertion depended on terminal line wrapping. The test now normalizes
whitespace before checking the recovery guidance.

Historical: the named recovery-status test is absent; current status coverage checks a changed-candidate condition.
