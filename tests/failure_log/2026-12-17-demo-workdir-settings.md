- date: 2026-12-17
- test: `tests/test_smart_router_demo_review.py::test_actual_workdir_settings_win_over_shell_context_without_chdir`
- kind: caught regression
- PR: pending

Preflight resolved project settings from the invoking shell. It now resolves every prepared arm/task context without process-wide chdir, with optional cwd parameters that preserve existing helper defaults.
