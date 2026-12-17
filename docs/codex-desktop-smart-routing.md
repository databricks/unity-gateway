# Codex Desktop subagent routing

## Managed installation

With Smart Routing enabled in the workspace's agent configuration, MDM's
`ug configure --global --mdm` installs UG's hook in native `requirements.toml`.
Codex trusts that managed source by policy; users do not approve this hook.
An administrator running `ug configure --global` locally gets the same behavior.
This requires Codex 0.177.4 or newer and a shared UG/Python installation, as supplied
by the MDM scripts. A user-home installation is not installed as a system hook.
Provider-service and model-location configurations retain the limitations below.

The managed command resolves the developer's own authentication and native catalog
when it runs, without referring to MDM's root-account home or profile. A new user can
route children among the models in the installed machine policy before ever launching
`ug codex`. Without a matching configured model, native delegation continues unchanged.

Managed hooks remain installed when a user runs `ug chatgpt-desktop-smart-routing off`;
a per-user, workspace-scoped preference disables routing. On re-enables it without
approval. User configure removes unchanged UG user hooks superseded by the managed
source; retained user hooks cannot also route. Other hooks and edited handlers stay
untouched and retain their own native approval requirements.

Native Codex 0.177.4 was checked in an isolated Linux container against generated
requirements: it reports one enabled UG handler with `isManaged: true` and
`trustStatus: managed`, with no warnings, errors or user approval. The generated
command also executes successfully. This does not establish macOS MDM enrollment
or a live Desktop inference run.

## User installation

Configure Codex for your chosen workspace/profile. If workspace policy already enables
Smart Routing, the first command is enough. Otherwise opt in with the second:

```bash
ug configure --agents codex
ug chatgpt-desktop-smart-routing on
```

Ordinary `ug configure` and MDM's `ug configure --global` configure both CLI and Desktop.
The router uses configured models visible in Codex's existing catalog. It does not
discover additional models, build a Desktop-only list, or use a launch-time provider
override such as `ug codex --provider ...`. Models that use native v2 code mode keep
their protocol and can spawn children through code mode. When workspace policy enables
routing, configure installs and trusts the user hook if no managed hook is available.
Reconfigure refreshes an existing opt-in; an explicit off overrides the workspace default.

For an existing native gateway setup, `configure --user` refreshes the user catalog
without changing machine settings. A fresh installation needs ordinary configure to
establish the native gateway provider; on reports missing provider setup rather than
writing native settings itself.

On installs one user-level `PreToolUse` hook. It does not change collaboration
settings or make delegation tools available if Desktop doesn't expose them.
UG asks native Codex to trust only that
exact handler and native hash, then verifies that Codex reports it trusted. Other hooks
and their approvals remain unchanged; an already trusted handler needs no new approval.
An explicit reconfigure retries approval when an unchanged hook is still untrusted.
Native approvals remain user choices after off/revert; UG removes its hook, and does
not delete native trust entries. If desired,
revoke approval through Codex's native hook controls before removing the hook.
This uses the installed Codex app-server's hook API (verified with Codex 0.177.4).

If automatic approval fails, the hook stays installed. Routing is not active until
Codex trusts it. Choose **Review hooks** in the composer when offered, or
**Settings > Hooks**, and approve only UG's `PreToolUse` handler. If Desktop has no hook
approval UI, launch its bundled Codex CLI and type `/hooks` interactively. The usual macOS path is
`/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`.
Restart Desktop and start a fresh conversation after approval.

Leave the child's model unspecified. The hook calls the existing router and rewrites
only the native model field. Parent model, task text, native nicknames, and explicit
child models stay unchanged. Successful routes are silent. Existing routing logs retain
the chosen model and rationale:

```bash
ug smart-router-logs --harness codex --session <session-id> --format table
ug chatgpt-desktop-smart-routing status
ug chatgpt-desktop-smart-routing off
```

For a user installation, on records a workspace-scoped opt-in. Off records an override and removes it while preserving other
hooks. Edited handlers remain on disk but cannot route. On refuses conflicting edits
or unrecognized handlers. Review those handlers manually. There is no separate
catalog backup. Status checks
hook presence and stale configuration, not native trust or inference. Routing commands
are user-only and accept neither `--user` nor `--global`; root `ug --dry-run ...` makes
no changes. Revert includes hook cleanup and clears this workspace's opt-in. Unreadable or
symlinked hook files are preserved with manual cleanup guidance; if the optional
preference file cannot be saved, revert finishes cleanup, warns, and leaves routing off.
The shared hook lock stays to protect concurrent setup.

An unprivileged revert leaves a machine policy hook in place and disables it for
that user. An administrator reverting the machine installation removes the UG
handler, preserving pre-existing and edited handlers. Without a remaining machine
hook, revert forgets this workspace's routing choice: the next configure uses the
current admin default.

On/off never edit, repair, replace, or restore model catalogs. Configure preserves
foreign user references. If native configuration is incompatible or its catalog is
missing, on gives reconfigure guidance; custom/managed catalog owners must supply
compatible metadata themselves.

Routing requires matching workspace, profile, provider, selector headers, catalog,
and a fresh Desktop session. After configuration changes, reconfigure and start a fresh
conversation. CLI sessions, project configuration
overrides, selected native profiles, subscription relays, dynamic workspace selectors,
managed wildcard/provider/location sources, and encrypted assignments are unsupported.
Guard, authentication, or router failures leave native delegation unchanged, including
configuration changes while selection is pending. Desktop chat toggles are deferred.

Local tests cover configure/on/selection/off with temporary files and a loopback router,
both native protocol payloads, ownership, workspace isolation, and fallback. The macOS
Desktop test verifies native hook approval and a child file read on the router-selected
model with both GPT v2 and GLM v1 parents. Windows Desktop routing and child-header
rendering still need live validation.
