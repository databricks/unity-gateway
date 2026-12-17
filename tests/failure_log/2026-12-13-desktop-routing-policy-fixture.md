- date: 2026-12-13
- test: `tests/test_codex_desktop_routing.py::test_on_uses_policy_allowlist_instead_of_cached_inventory`
- kind: test bug
- PR: #2231

A new policy fixture wrote an internal `models` list into the raw persisted
configuration, where normalization correctly ignores it. Current `sources`
and legacy `model_services` are the supported persisted list fields. Allowlist
and runtime-before-auth cases now exercise those actual inputs through the
normal policy loader instead of claiming an unsupported wire shape is enforced.

Historical test name: current policy tests use different fixtures and scenario names.
