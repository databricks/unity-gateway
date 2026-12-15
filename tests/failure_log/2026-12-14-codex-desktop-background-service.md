- date: 2026-12-14
- test: `tests/test_agent_codex.py::TestCodexManagedConfig` (the Codex desktop tracing and relay service tests), `tests/test_mdm_uninstall.py::test_uninstall_scripts_stay_aligned_with_ug_path_constants`
- kind: change detector
- PR: #2343

The Codex app's trace exporter and ChatGPT / model service relay moved from their own
`ug-codex-otel` service onto ug's shared background service. The tests asserted that service's unit,
LaunchAgent and scheduled task text, the exact `systemctl`, `launchctl` and `schtasks` call
sequences, `_allocate_otel_port`, and ports parsed back out of the unit, so they failed on the
correct change. They now assert the listeners registered with the background service, the URLs in the
Codex app's config, and the move from an earlier version's unit, LaunchAgent and task file; the
service manager lifecycle is covered once in `tests/test_background_service.py`. The uninstall script
check now covers the background service's label beside the legacy one.
