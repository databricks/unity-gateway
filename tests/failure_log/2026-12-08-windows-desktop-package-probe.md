- date: 2026-12-08
- test: Windows Cowork Databricks Hosted configuration, CI run 48027621611
- kind: pending investigation
- PR: #2224

The installed Desktop package check timed out after 30 seconds, leaving no
Desktop profile. The native probe combined package enumeration, manifest query
and executable validation without reporting which operation stalled. Installation
had completed, but that does not establish the cause of the subsequent timeout.

Emit fixed phase markers to the probe's captured stderr and include only the last
recognized phase in its existing timeout error. The Windows CI configure harness
retains that phase, observation time and CI identity in configuration.json, which
is already uploaded after failure. No raw stderr is added to the timeout error or
artifact. Package validation, exception type and 30-second limit stay unchanged.

Parser/privacy cases and a real subprocess timeout cover partial stderr retention.
Native Windows Appx phase emission and rendered-output artifact capture require CI
validation; the underlying package-query cause remains unresolved.
