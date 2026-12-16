- date: 2026-12-16
- test: `tests/test_cli.py::TestExternalCodexConfigCatalog::test_late_managed_config_keeps_its_discovery_decision`
- kind: caught regression
- PR: pending

A first launch that deferred discovery before receiving managed policy could fail the existing availability check with no saved model list. Restore the original first-run discovery when that policy supersedes the configured catalog and no saved models exist.
