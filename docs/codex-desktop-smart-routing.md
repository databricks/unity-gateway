# Codex Desktop subagent routing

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
to code mode. Configure does not enable routing or approve hooks.

For an existing native gateway setup, `configure --user` refreshes the user catalog
without changing machine settings. A fresh installation needs ordinary configure to
establish the native gateway provider; on reports missing provider setup rather than
writing native settings itself.

Upgrading from `e7b3b46e`: run `ug codex-desktop-smart-routing off` with the old build
before switching builds or reconfiguring. This removes its owned hook and restores
unchanged opt-in catalog edits while its backup still applies. Then run configure/on
as above. If already upgraded, use the old build's off command, or remove only its old
UG hook manually; manual removal does not restore catalogs.

On installs one user-level `PreToolUse` hook. Choose **Review hooks** in the composer
when offered, or **Settings > Hooks**, and allow only UG's `PreToolUse` handler.
The CLI offers a user-initiated `codex://settings` link to general Codex settings;
it does not launch the app, approve hooks, or link directly to the Hooks page.
Restart Desktop and start a fresh conversation. If Desktop has no hook approval UI,
launch its bundled Codex CLI and type `/hooks` interactively. The usual macOS path is
`/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`.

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
hook presence, not native trust or inference. `--user` is optional; `--global` is
rejected and root `ug --dry-run ...` makes no changes. Revert includes hook cleanup.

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
