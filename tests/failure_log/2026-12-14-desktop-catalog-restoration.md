- date: 2026-12-14
- test: `tests/test_codex_desktop_routing.py::test_off_restores_discovery_and_preserves_native_settings`, `tests/test_codex_desktop_routing.py::test_off_restores_repaired_catalog_bytes`
- kind: caught regression
- PR: #2231

Desktop opt-in could create or narrow the shared Codex catalog, but off removed
only the routing hook. Track the catalog baseline, installed fingerprint, added
reference, and workspace-policy fingerprint in the existing ownership record.
Off restores still-owned changes while preserving later edits and unrelated
settings. Failed cleanup rolls back and keeps disabled restoration data for retry.
Normal configure takes ownership of its resulting catalog; Desktop refresh no
longer recreates a catalog/reference configure removed for native discovery.

Follow-up review reproduced policy A → on → policy B → on → off restoring stale
policy A bytes. Retain disabled provenance until normal configure takes ownership,
and refuse rebasing an unchanged catalog across different policy candidates.
Regression cases cover repeated off/on, unchanged candidate pools, authoritative
configure after a workspace switch, and both machine-policy and user-cache races.

Superseded: configure owns the separate Desktop catalog; toggling routing no longer saves or restores catalog bytes.
