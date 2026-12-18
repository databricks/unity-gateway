- date: 2026-12-18
- test: `tests/test_configure_preserve_sessions.py`, `tests/test_managed_config_overrides.py`, `tests/test_published_agent_config.py`, `tests/test_codex_admin_hooks.py`
- kind: change detector
- PR: https://github.com/databricks/unity-gateway/pull/2495

Linux-mode component fixtures did not redirect the new policy reader or isolate
its administrator checks. CI therefore inspected unprivileged temporary paths on
Linux and the host ProgramData policy on Windows. Point the reader at each fixture's
requirements file and model the privileged boundary alongside its existing fake writer.
The preserve-sessions fixture has no saved published hook policy, so model that input
explicitly; unreadable ownership refusal remains covered in the policy tests.
Windows component tests now create directory symlinks as directories and model POSIX
mode bits for the POSIX session-permission case. No assertions or checks were removed.
