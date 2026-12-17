- date: 2026-12-14
- test: `tests/test_codex_desktop_routing.py::test_malformed_custom_oauth_preserves_native_delegation`, `tests/test_codex_desktop_routing.py::test_changed_refresh_announces_fresh_conversation_and_rejects_old_thread`
- kind: caught regression
- PR: #2231

Malformed saved custom-OAuth fields raise `KeyError` outside the old hook
exception list. The runtime hook boundary now contains ordinary helper failures
and preserves native delegation without printing private exception details.
Configuration failures remain visible through their existing paths.

Successful refresh could advance the routing snapshot's timestamp and silently
make open Desktop threads ineligible. Snapshot changes now print guidance to
restart Desktop and start a fresh conversation. Unchanged refresh retains its
timestamp and emits no restart notice. Tests retain authentication guards and
exercise the real malformed custom-OAuth argument path without network calls.

Historical: the named OAuth and refresh cases are absent; current exception containment alone does not prove those scenarios.
