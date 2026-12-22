- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_wildcard_policy_configures_and_routes_desktop`
- kind: caught regression
- PR: #2617

Desktop compared wildcard sources literally with visible catalog IDs, so wildcard-only policy prevented setup and mixed policy omitted wildcard models. Match configured sources against visible IDs.
