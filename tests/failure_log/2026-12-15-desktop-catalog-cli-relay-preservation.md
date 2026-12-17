- date: 2026-12-15
- test: `tests/test_cli.py::TestAutoConfigureOnFirstRun::test_signed_out_configure_allows_login_without_reconfiguring`
- kind: caught regression
- PR: #2231

Unconditionally enabling collaboration during CLI catalog rebuilds changed an unchanged
subscription-capable catalog after configure. CLI rebuilds now retain collaboration only
when its existing catalog already enabled it. Desktop configure enables collaboration
for its standard gateway catalog; subscription routing and authentication remain unchanged.

Historical: current isolation uses separate catalog copies rather than retaining collaboration in the CLI catalog.
