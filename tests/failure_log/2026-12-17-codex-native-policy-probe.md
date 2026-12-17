- date: 2026-12-17
- test: `scripts/validate_codex_admin_hooks.py`
- kind: test bug
- PR: not opened

The initial native probe compared binary stdout to text, omitted creation of CODEX_HOME,
and assumed an untrusted hook's configured `enabled` field meant it had been admitted.
The probe now decodes version output, creates its isolated home, checks `trustStatus`,
and separately verifies the untrusted hook never starts. Disposable device/temp mounts
and protected fixture code are required; host permissions are never changed.
