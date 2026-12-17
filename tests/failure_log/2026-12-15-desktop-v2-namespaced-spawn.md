- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_native_protocols_route_at_http_boundary`
- kind: caught regression
- PR: #2231

Native 0.177.4 wraps v2 tools in its effective namespace (default `collaboration`),
preserves that identity through code-mode dispatch, and concatenates the namespace
and function name for hook stdin. The resulting `collaborationspawn_agent` matched
neither Desktop's installed hook matcher nor its payload-name gate. CLI's shared
suffix classifier already recognizes it.

Before the fix, the new system.ai GPT/v2 boundary case returned no hook output or
decision; three installed-matcher/fallback cases also failed. Existing cases passed.
Desktop now registers only its effective native spawn identities and uses the shared
CLI classifier followed by an exact runtime allowlist. User and managed namespaces
are honored without changing them. Loopback HTTP regressions cover missing/null
model, explicit override, disabled routing and router failure. Source-derived payload
tests are not a successful native transport replay or live Mac acceptance.

Current coverage: the native protocol matrix checks dispatch, and the separate loopback journey checks selection; the former combined HTTP test name is absent.
