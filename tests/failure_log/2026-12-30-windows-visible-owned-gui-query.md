- date: 2026-12-30
- test: `tests/integration/test_ug_codex_desktop_windows.py::test_ug_codex_desktop_windows_session_commands`
- kind: test bug
- PR: #2683

Run 52830571337 at cc1b selected the resource native, then failed in GUI discovery
with PermissionError/WinError 5 from OpenProcess. Actual denied PID/visibility were
not captured, so no live process cause is assigned. Source queried every owned job
image before enumerating visible windows. A real-waiter component fixture with an
owned visible GUI plus an owned nonvisible query-denied child reproduces that defect.

Enumerate job membership and visible window owners before image queries; query only
their intersection. Keep strict failure for every visible owned indeterminate image,
even alongside an exact GUI match. No privilege/elevation, error skip, guessed GUI or
alternate identity. Existing exact-image/uniqueness checks, known-exited handling,
direct launch, job cleanup and journey assertions remain intact.

Add a bounded flat return/error artifact with fixed counts, booleans, stage/error
enums and numeric WinError only. Failed-query owned/visible booleans refer to the
observed snapshot. Reset snapshot availability per attempt; no process IDs, raw paths,
images, argv, environment, payloads or exception text. Startup metadata also replaces
persisted IDs with booleans. Only diagnostic write errors are suppressed; original
image failures re-raise unchanged. Components cover relevant/irrelevant denial,
unowned windows, duplicate images, missing/exited images, bounded counts and storage
or later-inventory failure without stale snapshots. Live GUI acceptance remains pending.
