- date: 2026-12-06
- test: `tests/test_e2e.py::TestGeminiLaunch::test_launch_gemini_per_model[system.ai.gemini-4-carbon]`
- kind: pending investigation
- PR: #2168

Main run [47632038202](https://github.com/databricks/unity-gateway/actions/runs/47632038202/job/146026644591)
used Gemini CLI 0.44.1 and timed out twice after 60 seconds with no stdout. The case
tags were `9c3cd9b6b686b42a9cdc579e` and `3271c04734e9e805de9b555c`.
The merged LOW-thinking setup was already present. Upstream usage and failure-history
queries require workspace authentication unavailable to this automation; neither a
provider delay nor a CLI startup problem is established.

This diagnostics-only change reuses the reviewed collector from closed, unmerged
[PR 2131](https://github.com/databricks/unity-gateway/pull/2131). Open
[PR 2166](https://github.com/databricks/unity-gateway/pull/2166) instruments the separate
HTTP auth-recovery smoke helper and does not observe the native CLI launch.

Only an existing pytest retry enables native telemetry. First attempts, model,
assertions, retry counts and deadlines stay unchanged. The shared launch entrypoint
covers every discovered Gemini model on Linux and Windows; fresh-install checks do
not launch a CLI, and auth-recovery HTTP instrumentation belongs to PR 2166.

Retrieve `gemini-launch-diagnostics-<OS>` from the failed run within three days. Each
case-tagged JSON file contains bounded allowlisted lifecycle metadata, hashed session
and prompt IDs, timestamps, status codes and CI/version context. Raw prompts, bodies,
headers and errors are discarded in memory. Native file export is unsuitable because
it can persist system instructions even with prompt logging disabled. The collector
only receives telemetry on loopback; it does not proxy inference.

`api_request` precedes the HTTP generator, not proven network dispatch; `api_response`
means stream completion, not first byte. Missing batched events are inconclusive.
The artifact reports missing capture, collection errors and a bounded one-second
post-exit drain. Telemetry can affect the retry and events near a kill can be lost.
Native Windows and live gateway validation remain separate from local checks. This
change does not claim to fix the timeout.
