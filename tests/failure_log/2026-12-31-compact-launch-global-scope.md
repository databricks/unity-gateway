- date: 2026-12-31
- test: `tests/test_cli.py::TestConfigureScopeFlags::test_enable_smart_routing_uses_compact_default`
- kind: test bug
- PR: #2829

The new launch assertion expected a stored global scope even when global was already the default. Check the effective saved scope against the active scope at launch.
