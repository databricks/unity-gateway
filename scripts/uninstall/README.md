# Uninstall Unity Gateway

Standalone uninstall scripts for both local developer installations and MDM-provisioned devices.

| Platform | Uninstall script | Execution context |
| --- | --- | --- |
| macOS | [macos-uninstall.sh](macos-uninstall.sh) | `root` (`sudo` or Jamf Pro) |
| Windows | [windows-uninstall.ps1](windows-uninstall.ps1) | 64-bit Administrator or `SYSTEM` (Intune) |

- For local developer installations with user-owned machine backups, run `ug revert` interactively
  first before running the uninstall script.
- If the device is managed by an MDM provisioning policy, remove it from that policy's scope first
  so a later check-in does not reinstall `ug`.
- On Windows, `scripts/mdm/windows-provision.ps1 -Uninstall` remains the bundled Win32 package
  uninstall command, while `windows-uninstall.ps1` works standalone even if `ug` or the provisioning
  package is missing and adds `-DryRun`, `-PurgeAgentSettings`, and `-RemoveMdmTools`.

Preview the operation first:

```bash
sudo ./scripts/uninstall/macos-uninstall.sh --dry-run --all-users
sudo ./scripts/uninstall/macos-uninstall.sh --all-users
```

```powershell
.\scripts\uninstall\windows-uninstall.ps1 -DryRun -AllUsers
.\scripts\uninstall\windows-uninstall.ps1 -AllUsers
```

## How it works

By default the scripts run `ug revert`, sweep ug-owned files and the Codex telemetry service, remove
`ug` and legacy `ucode`, and leave companion tools installed. macOS reverts machine-wide files as
`root` and then reverts each selected user with `UG_SKIP_OS_SETTINGS=1`. Windows reverts and cleans
the machine plus the invoking elevated user's own profile; when running as `SYSTEM`
(for example via Intune), they delegate per-user revert and cleanup to a one-shot
Limited-token scheduled task running as each target user (`Interactive` for logged-on users, `S4U` for logged-off users). If a
user-context task cannot run and the profile still holds UG state, the `ug` runtime is retained so
that user can revert under their own session.

If `ug` is missing, revert fails, or `--skip-revert` / `-SkipRevert` is passed, the scripts fall
back to ownership-aware direct cleanup:
- Unrelated shared managed policy files (`managed-settings.json`, foreign Desktop policy,
  `/etc/codex/*.toml` / `ProgramData\OpenAI\Codex\*.toml`) are **preserved** (with a warning) rather
  than deleted.
- Owned Claude Desktop MDM policy (macOS plist matching ug's helper; Windows
  `HKLM\SOFTWARE\Policies\Claude` values recorded in `ownership.json`) is removed before deleting
  the helper files.
- Recovery state (`.ucode`, `/var/root/.ucode`, `agents-state.json`) and the `ug` runtime are
  **retained** when revert did not succeed or Desktop policy could not be removed so `ug revert`
  can be retried without breaking referenced policy helpers, unless `--purge-agent-settings` /
  `-PurgeAgentSettings` is explicitly passed (on macOS, user-owned
  `~/.ucode/managed-backups/manifest.json` from bare `ug configure` is still preserved if revert did
  not succeed, even under purge).

## Options

| macOS option | Windows parameter | Effect |
| --- | --- | --- |
| `--dry-run` | `-DryRun` | Preview without executing changes. |
| `--user NAME` (repeatable) | `-User NAME[,NAME...]` | Select user profiles. |
| `--all-users` | `-AllUsers` | Select all real local user profiles. |
| `--purge-agent-settings` | `-PurgeAgentSettings` | Delete all listed user-authored agent settings (Claude/Codex/Copilot/Gemini/Cursor configs, skills, Claude-3p profiles, `.ucode` backups, VS Code extension) and any **fully UG-owned** machine-managed Claude/Codex policy files (mixed policies with non-UG admin keys are preserved and reported as failures so the runtime stays intact). In Claude Desktop's `claude_desktop_config.json`, remove only ug's entries and keep the user's own servers and settings. |
| `--skip-revert` | `-SkipRevert` | Do not run `ug revert`. |
| `--remove-mdm-tools` | `-RemoveMdmTools` | Also remove MDM companion tools (on macOS, symlinks into `/usr/local/unity-gateway` and global npm `@anthropic-ai/claude-code`/`@openai/codex` under `/usr/local`; on Windows, requires a ug deployment marker inside `-Prefix`). |
| `--help`, `-h` | — | Show macOS usage. |
| — | `-Prefix PATH` | Override the Windows installation prefix (default `%ProgramW6432%\UnityGateway`). |

Without user selection, macOS uses `SUDO_USER` or the console user (falling back to all local users
when running as `root` with no console user, e.g. at `loginwindow`); Windows uses the elevated user,
or all real local profiles when running as `SYSTEM`. `--user` and `--all-users` (or their Windows
counterparts) are mutually exclusive. Jamf passes its three standard arguments before any macOS
script options; unlike provisioning, the uninstall script needs no credentials or workspace
parameters.

Quit Claude Desktop before purging its MCP entries and reopen it afterward.
Desktop MCP cleanup also works when ug or its saved state is missing, or revert is skipped.
It recognizes entries whose `command` filename is `ug` or `ucode` (including Windows wrappers)
and whose first argument is `mcp-proxy`. Other entries and top-level settings stay intact;
malformed Desktop configs (including non-finite JSON values) and symlinks are left
untouched with a warning. UTF-8 BOMs are accepted and replacements are BOM-free.
Cleanup takes ug's per-user Desktop MCP lock and skips on a timeout or concurrent
Desktop edit. The shared file is never deleted. On Windows, roaming AppData is
resolved in the invoking user's context or the other selected user's limited-token
task, including redirected folders. Dry run cannot inspect another user's Desktop
file without that task and says so instead of guessing. If an extra Desktop-only
check cannot run for another profile, cleanup warns without blocking uninstall or
retaining the runtime; failures to clean actual UG state or other purge targets
remain blocking.

`--purge-agent-settings` / `-PurgeAgentSettings` does not remove other agent applications or foreign
Claude Desktop MDM policies owned by another deployment. `--remove-mdm-tools` on macOS leaves
standalone binaries whose provenance cannot be established; Windows leaves shared Git and execution
policy unchanged.
