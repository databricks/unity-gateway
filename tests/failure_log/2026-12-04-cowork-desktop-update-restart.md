- date: 2026-12-04
- test: macOS Cowork MCP tasks across Databricks Hosted and Anthropic MPS
- kind: test bug
- PR: #2117

The PR reference identifies the [original failing Hosted MCP run](https://github.com/databricks/unity-gateway/actions/runs/47447070850/job/145439732496).
Desktop's native log records an update downloaded after the preceding launch exited
uncleanly, followed by `[evt:unclean-exit-install] Restarting to install Claude 18.35363.2`
at 23:40:30 UTC and `beforeQuitForUpdate` at 23:40:31. The probe then reported
`Claude process is unavailable`; its child exited normally. This was an actual updater
shutdown, not a transient process lookup. The [Anthropic MCP run](https://github.com/databricks/unity-gateway/actions/runs/47443372898/job/145426694768)
independently records the same updater signature at 23:09:10 UTC.

Both shared CI installers now apply the documented `disableAutoUpdates` machine policy
before any Desktop launch. This preserves the pinned build across all existing baseline,
file, skill, MCP and routing lanes on macOS and Windows, including staging and cache hits.
Other policy values are preserved and readback failures stop installation. Native identity,
completion, model, tool and routing assertions remain. No task is replayed or relaunched.
Component checks cover policy writes/preservation/error handling, including failed atomic
replacement without changing the existing plist. In [run 47450786025](https://github.com/databricks/unity-gateway/actions/runs/47450786025),
native macOS and Windows logs confirmed `Auto-updates disabled by enterprise policy`.
The macOS verified installed-app cache-hit path still needs native verification.
