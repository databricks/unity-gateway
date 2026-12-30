- date: 2026-12-30
- test: `tests/integration/test_ug_codex_desktop_windows.py::test_ug_codex_desktop_windows_session_commands`
- kind: pending investigation
- PR: #2683

Run 52817767184 recorded two eligible native candidates and correctly failed
ambiguity before the CLI probe. Its bounded public app.asar capture delegated
resolution to shared helpers whose definitions/import binding were absent.
Candidate names, the existing GUI constant and compatibility probes do not
establish the pinned native selector. No binary choice is made in this increment.

Add Windows-only source observation at CODEX_WINDOWS_REGISTERED_CORE and
codexWindowsAppContainedCore with 16 KiB on each side. Existing CLI/runtime
references retain priority under the unchanged combined 16-reference/source cap.
Per-anchor/source/context limits stay bounded; omitted references, truncated
context and unresolved definitions are explicit. Mac defaults remain unchanged.
The public build flag remains unresolved/getter_mapping_not_established rather
than guessing its JSON mapping or parsing/exporting whole package JSON.

Optional public AppxManifest observation reads only a contained regular file,
bounded to 256 KiB, 16 applications and 4096 characters per executable literal.
Windows drive/UNC/rooted/parent paths, invalid XML/DTDs and unsafe boundaries fail
with fixed unresolved labels. Only normalized relative declarations are retained,
without raw XML or exception text, and they never filter/select native candidates.

Real-file regressions cover nearby source context, existing runtime-reference
priority, missing/omitted definitions, caps, manifest boundaries/privacy and
continued native ambiguity. Existing Mac reader tests remain unchanged. Full
journey assertions and native discovery/control guards remain unchanged. No
production, workflow, native probe, live/CI/auth/network or git action was taken.
Actual pinned helper resolution, native CLI and GUI acceptance remain outstanding.
