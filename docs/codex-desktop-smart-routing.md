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
when it runs, without referring to MDM's root-account home or profile. Configure
prepares the machine catalog, preserving explicit model restrictions. Unrestricted
managed installs retain bundled models. No trust hashes or bypass flags are written.

Managed hooks remain installed when a user runs `ug codex-desktop-smart-routing off`;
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

Configure Codex for your chosen workspace/profile, then enable routing:

```bash
ug configure --agents codex
ug codex-desktop-smart-routing on
```

Configure prepares native model metadata using UG's existing catalog builder. Standard
gateway configurations receive a Desktop catalog, including when no static model list
was selected. Unrestricted catalogs retain the native bundled menu; static managed
lists stay restrictive, and routing only offers configured workspace candidates.
GPT v2 models keep their native protocol/tool mode and expose collaboration
to code mode. Without a managed hook, configure does not enable routing or approve hooks.
The user CLI catalog retains native metadata. UG-owned machine-wide catalogs also
expose collaboration, because native managed settings take precedence over the
Desktop reference; their exact admin model restrictions remain unchanged.

For an existing native gateway setup, `configure --user` refreshes the user catalog
without changing machine settings. A fresh installation needs ordinary configure to
establish the native gateway provider; on reports missing provider setup rather than
writing native settings itself.

Upgrading from `e7b3b46e`: run `ug codex-desktop-smart-routing off` with the old build
before switching builds or reconfiguring. This removes its owned hook and restores
unchanged opt-in catalog edits while its backup still applies. Then run configure/on
as above. If already upgraded, use the old build's off command, or remove only its old
UG hook manually; manual removal does not restore catalogs.

On installs one user-level `PreToolUse` hook. In an interactive terminal, UG asks native
Codex for that handler's command and trigger, displays both, and asks for approval
(default **No**). Only an explicit **Yes** lets Codex save approval for that exact
handler and native hash. UG then verifies that Codex reports it trusted. Other hooks
and their approvals remain unchanged; an already trusted handler needs no new approval.
Native approvals remain user choices after off/revert; UG removes its hook, and does
not delete native trust entries that may have existed before UG's prompt. If desired,
revoke approval through Codex's native hook controls before removing the hook.
This uses the installed Codex app-server's hook API (verified with Codex 0.177.4).

Declining, noninteractive setup, disabled hooks, or an unavailable API leaves approval
manual and says so. Choose **Review hooks** in the composer when offered, or
**Settings > Hooks**, and allow only UG's `PreToolUse` handler. If Desktop has no hook
approval UI, launch its bundled Codex CLI and type `/hooks` interactively. The usual macOS path is
`/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`.
Restart Desktop and start a fresh conversation after approval.

Leave the child's model unspecified. The hook calls the existing router and rewrites
only the native model field. Parent model, task text, native nicknames, and explicit
child models stay unchanged. Successful routes are silent. Existing routing logs retain
the chosen model and rationale:

```bash
ug smart-router-logs --harness codex --session <session-id> --format table
ug codex-desktop-smart-routing status
ug codex-desktop-smart-routing off
```

For a user installation, the installed, unchanged hook is the opt-in. Off removes it while preserving other
hooks. Edited handlers remain on disk but cannot route. On refuses conflicting edits
or older handlers; remove those manually before enabling again. There is no separate
preference database for user-installed hooks, catalog backup, or specialized diagnostic command. Status checks
hook presence and stale configuration, not native trust or inference. Routing commands
are user-only and accept neither `--user` nor `--global`; root `ug --dry-run ...` makes
no changes. Revert includes hook cleanup. Unreadable or symlinked hook files are
preserved with manual cleanup guidance. The shared hook lock stays to protect concurrent setup.

On/off never edit, repair, replace, or restore model catalogs. Configure preserves
foreign user references. If native configuration is incompatible or its catalog is
missing, on gives reconfigure guidance; custom/managed catalog owners must supply
compatible metadata themselves.

Routing requires matching workspace, profile, provider, selector headers, catalog,
and a fresh Desktop session. Configuration changes invalidate the installed hook:
run on again and start a fresh conversation. CLI sessions, project configuration
overrides, selected native profiles, subscription relays, dynamic workspace selectors,
managed wildcard/provider/location sources, and encrypted assignments are unsupported.
Guard, authentication, or router failures leave native delegation unchanged, including
configuration changes while selection is pending. Desktop chat toggles are deferred.

Local tests cover configure/on/selection/off with temporary files and a loopback router,
both native protocol payloads, ownership, workspace isolation, and fallback. Native
macOS/Windows execution, GPT v2 inference, and child-header rendering still need live
validation; component tests do not establish those outcomes.
