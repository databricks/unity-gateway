- date: 2026-12-17
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: caught regression
- PR: #2423

On the Windows lane, ug's plugin never restarted the reopened app: the extension's debug log showed
the sync `changed` and then the restart `unsupported` 10 s later. The extension resolved the app's
executable with `powershell.exe (Get-Process -Id <pid>).Path` under a 10 s timeout, and PowerShell
took longer than that to start on the busy runner. The extension now hands the helper only the pid on
Windows, and `ug copilot-app-restart` reads the executable from the running process
(`system_cross_os.process_image`) before closing it, leaving the app running if it can't.
