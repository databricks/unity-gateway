# Uninstall Unity Gateway

Standalone uninstall scripts for both local developer installations and MDM-provisioned devices.

| Platform | Uninstall script | Execution context |
| --- | --- | --- |
| macOS | [macos-uninstall.sh](macos-uninstall.sh) | `root` (`sudo` or Jamf Pro) |
| Linux | [linux-uninstall.sh](linux-uninstall.sh) | `root` (`sudo` or an MDM/configuration-management runner) |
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

```bash
sudo ./scripts/uninstall/linux-uninstall.sh --dry-run --all-users
sudo ./scripts/uninstall/linux-uninstall.sh --all-users
```

```powershell
.\scripts\uninstall\windows-uninstall.ps1 -DryRun -AllUsers
.\scripts\uninstall\windows-uninstall.ps1 -AllUsers
```

## How it works

By default the scripts run `ug revert`, sweep ug-owned files and the Codex telemetry service, remove
`ug` and legacy `ucode`, and leave companion tools installed. macOS reverts machine-wide files as
`root` and then reverts each selected user with `UG_SKIP_OS_SETTINGS=1`. Linux does the same, running
per-user revert and file cleanup under each user's own privileges through
`setsid -w runuser -u <user> -- env -i` (homes and user enumeration use `getent` with `/etc/passwd` fallback;
`UID_MIN` from `/etc/login.defs` defaults to 1000; confirmed absent enumerated homes are skipped before
user switching when root can confirm absence,
while explicitly selected absent homes and uninspectable homes retain the runtime; symlinked homes are
refused, and linked parent paths are allowed only when root-owned and trusted), stripping the managed alias blocks from
`/etc/bash.bashrc`, `/etc/bashrc`, `/etc/zsh/zshrc` and `/etc/zshrc`, and disabling/stopping then
removing UG-marked per-user systemd units and wants links. With `--skip-revert`, units remain when
user state is kept. Whenever a device Copilot relay policy survives machine revert or purge, its
relay unit, user state, and runtime are kept. Windows reverts and cleans
the machine plus the invoking elevated user's own profile; when running as `SYSTEM` (for example via
Intune), it delegates per-user revert and cleanup to a one-shot Limited-token scheduled task running
as each target user (`Interactive` for logged-on users, `S4U` for logged-off users). If a
user-context task cannot run and the profile still holds UG state, the `ug` runtime is retained so
that user can revert under their own session.

If `ug` is missing, revert fails, or `--skip-revert` / `-SkipRevert` is passed, the scripts fall
back to ownership-aware direct cleanup:
- Unrelated shared managed policy files (`managed-settings.json`, foreign Desktop policy,
  `/etc/codex/*.toml`, `/etc/kilo/kilo.json`, `/etc/opencode/opencode.json` /
  `ProgramData\OpenAI\Codex\*.toml`) are **preserved**
  (with a warning) rather than deleted. On Linux, the device-wide Copilot URL is cleared by
  machine `ug revert` or removal of fully UG-owned policy under purge; user-owned background-service
  files never authorize root to strip it.
- Owned Claude Desktop MDM policy (macOS plist matching ug's helper; Windows
  `HKLM\SOFTWARE\Policies\Claude` values recorded in `ownership.json`) is removed before deleting
  the helper files. Linux has no Claude Desktop MDM policy.
- Recovery state (`.ucode`, `/var/root/.ucode` on macOS, `/root/.ucode` on Linux,
  `agents-state.json`) and the `ug` runtime are
  **retained** when revert did not succeed or Desktop policy could not be removed so `ug revert`
  can be retried without breaking referenced policy helpers, unless `--purge-agent-settings` /
  `-PurgeAgentSettings` is explicitly passed. macOS preserves user-owned
  `~/.ucode/managed-backups/manifest.json` after a failed revert even under purge; Linux preserves
  it and retains the runtime regardless of revert exit code or purge. Linux also retains root's
  machine-file backups and ownership marker. It checks each user's backups as that user, and root's as
  root, using a trusted Python interpreter; an incomplete inspection retains the runtime.

A real Linux uninstall exits nonzero whenever it retains the shared `ug` runtime, including with
`--skip-revert`. A dry run remains a preview and does not change files.

## Options

| macOS/Linux option | Windows parameter | Effect |
| --- | --- | --- |
| `--dry-run` | `-DryRun` | Preview without executing changes. |
| `--user NAME` (repeatable) | `-User NAME[,NAME...]` | Select user profiles. |
| `--all-users` | `-AllUsers` | Select all real local user profiles. |
| `--purge-agent-settings` | `-PurgeAgentSettings` | Delete listed user-authored agent settings (Claude/Codex/Copilot/Gemini/Genie/Cursor configs, skills, Claude-3p profiles, `.ucode` backups, VS Code extension) and only fully UG-owned shared policy left after machine revert; foreign or unmarked mixed policy remains intact and is reported as a failure. |
| `--skip-revert` | `-SkipRevert` | Do not run `ug revert`. |
| `--remove-mdm-tools` | `-RemoveMdmTools` | Also remove MDM companion tools (on macOS, symlinks into `/usr/local/unity-gateway` and global npm `@anthropic-ai/claude-code`/`@openai/codex` under `/usr/local`; on Linux, those npm packages plus the shared Node.js under `/usr/local/unity-gateway` and its `node`/`npm`/`npx` symlinks — only when both `/usr/local/lib/node_modules` and `/usr/local/unity-gateway/node/lib/node_modules` and their scoped package directories are safe to inspect and no unrelated packages remain; never the standalone Databricks CLI; on Windows, requires a ug deployment marker inside `-Prefix`). |
| `--help`, `-h` | — | Show macOS/Linux usage. |
| — | `-Prefix PATH` | Override the Windows installation prefix (default `%ProgramW6432%\UnityGateway`). |

Without user selection, macOS uses `SUDO_USER` or the console user (falling back to all local users
when running as `root` with no console user, e.g. at `loginwindow`); Linux uses `SUDO_USER` or all
real users with local homes (from `getent passwd`, or `/etc/passwd` as fallback, applying `UID_MIN`
from `/etc/login.defs` or defaulting to 1000, excluding `nobody`/`nfsnobody`/65534) when it runs
unattended as `root`; Windows uses the elevated user, or all real local profiles
when running as
`SYSTEM`. Linux also checks trusted `/home` and `/var/home` directories for unenumerated accounts,
looking up their owners by UID and retaining the runtime when unselected homes have UG state or a
discovered home is a symlink. Explicitly select non-enumerable NSS/LDAP accounts outside those
directories with `--user`; automatic discovery
cannot protect their shared-runtime dependencies. `--user` and `--all-users` (or their Windows
counterparts) are mutually exclusive. Jamf
passes its three standard arguments before any macOS script options, and the Linux script tolerates
the same leading positional arguments for configuration-management runners; unlike provisioning, the
uninstall scripts need no credentials or workspace parameters.

On Linux, explicit `--purge-agent-settings` treats a shared policy as fully UG-owned if it has a
`# Generated by Unity Gateway` header or its path is recorded in a root-owned, non-writable
`agents-state.json` under trusted directories. Purge may therefore delete later manual administrator
additions to that file as well.

`--purge-agent-settings` / `-PurgeAgentSettings` does not remove other agent applications or foreign
Claude Desktop MDM policies owned by another deployment. `--remove-mdm-tools` on macOS and Linux
leaves standalone binaries whose provenance cannot be established (on Linux this includes a `node`
symlink that does not point into `/usr/local/unity-gateway/node`). Linux also preserves untrusted
companion links and packages together with the shared Node runtime; a trusted global package may be
removed even if its companion link is already absent. Windows leaves shared Git and execution policy
unchanged. When MDM companion tools remain after a default Linux run, the script
records `/usr/local/unity-gateway/uninstalled-mdm-tools.json` as a witness so a follow-up
`--remove-mdm-tools` run can finish the job.
