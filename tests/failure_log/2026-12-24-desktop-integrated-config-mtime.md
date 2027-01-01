- date: 2026-12-24
- test: `tests/test_codex_desktop_routing.py::test_integrated_owned_root_routes_after_benign_native_config_write`
- kind: caught regression
- PR: #2683

A verified adapter-owned root stopped routing after an ordinary notify/MCP write
to user config.toml. The adapter allowed those native preferences, but the hook's
legacy post-session file-age guard rejected the whole file. The new regression
failed before the fix. This reproduces a semantic inconsistency; it does not
establish the precise cause of the later native retry failure.

Adapter and hook now share the same thirteen critical roots. After verified native
root registration, the adapter atomically writes a bounded private proof with a
digest binding root UUID, canonical cwd, full saved state/policy, critical settings
and model inventory. Only version, cwd, safe model IDs and digest are stored; no
credentials, configuration values or prompts are copied into the proof.

The hook exempts only user config.toml's age after validating exact private root
mapping, proof, transcript identity/provider/cwd, project guards and current local
configuration. Other policy/system/managed/hooks-file age checks remain strict.
Final route comparison uses critical settings only for verified integration;
legacy Desktop retains its full comparison. Inventory, managed state and policy
remain strict. Missing, malformed or foreign proof never falls back to another
root. Unavailable/caller-owned roots lose prior proof.

Regressions cover benign writes before/during selection, every critical root,
state/policy/catalog changes, malformed/missing/copied proof, exact cwd/transcript
binding, unchanged legacy behavior, proof privacy/bounds/revocation and frozen
on/off/explicit-child attribution without new authentication. Existing child
snapshot cases now register actual owned roots. Their first run exposed child
mapping directories created under a permissive umask; adapter creation now uses
0700 rather than weakening proof permission checks.

Native UI acceptance remains separate. The earlier native first-attempt logs
failure used the routing audit's independent ID instead of the public logs ID;
the parent owns that harness repair. This production patch changes no shared log
storage or IDs.
