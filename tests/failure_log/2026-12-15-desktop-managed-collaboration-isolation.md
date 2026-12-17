- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_real_configure_scopes_prepare_catalog_without_installing_hook`
- kind: caught regression
- PR: #2231

Deep-copying the Desktop catalog exposed a native-precedence regression: the UG-owned machine-wide catalog still overrides the user's Desktop reference, so ordinary/global static setup also needs collaboration metadata. Preserve that explicit managed capability preparation without aliasing the user CLI catalog or widening the admin model list. The configure component journey now checks both static/discovered sources in all three scopes, actual managed catalog contents, and successful on against the effective managed settings.
