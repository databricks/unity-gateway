- date: 2026-12-17
- test: `tests/test_smart_routing_config.py::test_nested_version_scope_overrides_and_restores_identity`
- kind: change detector
- PR: #2517

The test pinned a live empty or unknown env selector overriding the scoped
selection. The retirement mapping answers through the scoped selection, so a
no-op selector no longer shadows it; the override rows became known selectors
to keep proving the capture-and-restore identity, and the no-op selector's
behavior is covered by the unknown-selector mapping test.
