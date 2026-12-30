- date: 2026-12-17
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: caught regression
- PR: #2423

On the Windows lane, ug's plugin never restarted the reopened app. First the extension's debug log
showed the sync `changed` and then the restart `unsupported` 10 s later: the extension resolved the
app's executable through PowerShell under a 10 s timeout, and PowerShell took longer than that to
start on the busy runner. With the executable read from the pid instead, the restart helper started,
the app closed and nothing relaunched it: the app runs its extensions, and every process they start,
in a job object that ends with the app, and the helper ended with it even after asking to break away
from the job.

Nothing the app starts can reopen it on Windows, so the plugin no longer restarts the app there: it
posts its restart hint, and the user's next restart shows the models' names and icons. The journey
now asserts the hint on Windows and quits and reopens the app itself.
