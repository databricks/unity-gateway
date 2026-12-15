# Codex Desktop subagent routing

Configure Codex for your chosen workspace/profile, then enable routing:

```bash
ug configure --agents codex
ug codex-desktop-smart-routing on
```

After approving the hook and starting a new conversation, use `$smart-router off`,
`$smart-router on`, or `$smart-router status` in that conversation. These commands
change or show its routing preference for later child spawns; other conversations
are unaffected. Status cannot verify native hook approval. The user-level terminal
command still controls whether Desktop routing is installed at all.

Child names carry the routing state for usage attribution. Enabling adds the configured
recipe to Codex's user-level response metadata, which also applies to other Codex
sessions. Disabling removes it only when UG added it and it remains unchanged.
Desktop does not currently update the parent turn's state when a session preference
changes, so parent usage attribution is unavailable. Sessions that do not supply a
state can produce missing-state diagnostics while the shared recipe is configured.
Turning routing off through the skill is unavailable when Isaac feedback is required.

Configure prepares native model metadata using UG's existing catalog builder. Standard
gateway configurations receive a Desktop catalog, including when no static model list
was selected. Unrestricted catalogs retain the native bundled menu; static managed
lists stay restrictive, and routing only offers configured workspace candidates.
GPT v2 models keep their native protocol/tool mode and expose collaboration
to code mode. Configure does not enable routing or approve hooks.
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

The installed, unchanged hook is the opt-in. Off removes it while preserving other
hooks. Edited handlers remain on disk but cannot route. On refuses conflicting edits
or older handlers; remove those manually before enabling again. There is no separate
preference database, catalog backup, or specialized diagnostic command. Status checks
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
