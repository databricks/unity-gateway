# Deploy Unity Gateway with MDM

Use mobile device management (MDM) to install Unity Gateway on a pilot device, apply the
workspace's coding-agent configuration, and let developers sign in with their own accounts.

## 1. Publish the workspace configuration

Enable Claude Code and Codex in your workspace's coding-agent configuration and select models
that the provisioning service principal can access. Grant it the required access to configured
MCP servers and skills as well. Use a dedicated OAuth secret with the `ai-gateway:read` and
`unity-catalog:read` scopes for provisioning, not a developer's credentials.

## 2. Choose your platform

| Platform | Provisioning script | Uninstall script | Deployment instructions |
| --- | --- | --- | --- |
| macOS | [macos-provision.sh](macos-provision.sh) | [macos-uninstall.sh](macos-uninstall.sh) | [Jamf Pro setup](macos-setup.md) |
| Linux | [linux-provision.sh](linux-provision.sh) | — | [Linux](#linux) below |
| Windows | [windows-provision.ps1](windows-provision.ps1) | [windows-uninstall.ps1](windows-uninstall.ps1) | [Intune Win32 setup](windows-setup.md) |

For Windows, follow the numbered Intune guide in order: prepare the package, create a one-device
group, configure the app, assign it, and verify installation. Package preparation can use a
separate Windows VM from the enrolled deployment device. Do not run the installer manually
before checking Intune delivery.

## 3. Prepare the provisioning inputs

| Input | macOS | Windows |
| --- | --- | --- |
| Workspace URL | Policy parameter 4 | `-Workspace` |
| Service principal client ID | Policy parameter 5 | `-ClientId` |
| Service principal secret | Policy parameter 6 | `-ClientSecret` or process environment |
| Installation context | root | SYSTEM, 64-bit Windows PowerShell |

On macOS, the script authenticates `ug configure` with a short-lived token for a service principal
whose client id and secret come in as policy parameters; neither the credentials nor the token are
written to disk. See [macos-setup.md](macos-setup.md) for the full setup.

Intune install arguments can expose the secret through management or process logs; they are not
secure secret injection. Review the [Windows credential requirements](windows-setup.md#before-you-start)
before deployment. Do not embed credentials in the source script or package, and redact logs
before sharing them.

If your network requires PyPI or npm mirrors, configure approved registry endpoints in the
installer's process environment before packaging it. A working interactive-user network
connection does not establish that SYSTEM can download dependencies. The Windows guide has an
[optional proxy example](windows-setup.md#1-prepare-the-package).

## 4. Deploy to one device

Use the platform guide to assign the policy or app only to a pilot device. The script installs
shared dependencies, then runs `ug configure --global --mdm` to install the workspace policy and
supported agents' machine-wide settings. The shared runtime must be readable/runnable by
standard users, not installed under root's or SYSTEM's private profile.

On Windows, monitor the app's **Device install status**, not just the device Sync pane. The initial
pilot detects `C:\Program Files\UnityGateway\provisioned.json`, written after provisioning finishes.
If the marker already exists, Intune may report Installed without running the new package.

## 5. Verify as a developer

After Windows installation, restart or sign out and back in so terminals inherit the machine PATH.
On macOS, open a new terminal. Use a normal, non-administrator session:

```text
claude
```

Sign in to Databricks if prompted, complete a prompt, exit, and test Codex separately:

```text
codex
```

Confirm that requests use the expected workspace/models and that configured MCP servers and skills
work. Native agent launches do not establish the MDM wrapper behavior; follow the platform guide's
command-resolution checks too.

## 6. Expand and maintain the deployment

Expand the assignment only after the pilot succeeds. To rotate the provisioning secret, update the
deployment settings and verify a pilot provisioning run with the new secret before deleting the old
one. See the [Windows guide](windows-setup.md#8-restart-and-verify-as-a-developer) for Intune;
developers continue to authenticate with their own OAuth.

Review the platform guide before software updates or removal. Windows marker-existence detection
does not schedule recurring configuration refreshes. `ug revert` alone does not uninstall shared
tools or restore execution policy; the Windows script's `-Uninstall` handles its deployment files
and profile blocks, while leaving shared Git and execution policy unchanged.

For which settings a managed configure run owns, see the
[admin-managed agent settings reference](../../docs/admin-managed-settings-reference.md).

## Linux

`linux-provision.sh` does the same as the macOS script for an MDM or configuration management tool
that runs it as root. It takes the same arguments (`$4` workspace URL, `$5` client id, `$6` client
secret; `$1`-`$3` are ignored), installs `ug` and the Databricks CLI under `/usr/local`, and
installs Node.js 22 (checksum-pinned, under `/usr/local/unity-gateway/node`) if `node` or `npm` is
missing. `ug configure --global --mdm` then installs any missing Claude Code or Codex with
`npm install -g` into `/usr/local`, and writes the machine-wide files under `/etc/unitygateway/`,
`/etc/claude-code/` and `/etc/codex/`. Agents already on the `PATH` are reused, not migrated to
npm; remove an earlier native install before rerunning if npm should own it. It adds the same
`claude` and `codex` aliases to whichever of `/etc/bash.bashrc`, `/etc/bashrc`, `/etc/zsh/zshrc`
and `/etc/zshrc` exist. It installs any missing `curl`, `git`,
`python3`, `tar` or `unzip` with `apt-get` or `dnf`. For example:

```bash
sudo bash linux-provision.sh _ _ _ https://myws.cloud.databricks.com "$CLIENT_ID" "$CLIENT_SECRET"
```

The client secret is visible to other local users in the process list while the script runs, as
with any tool that passes it as an argument. The service principal setup in
[macos-setup.md](macos-setup.md) applies unchanged.

## Uninstall

The standalone uninstall scripts work for both MDM-provisioned and local installations (on Windows,
`windows-provision.ps1 -Uninstall` remains the bundled Win32 package uninstall command, while
`windows-uninstall.ps1` works standalone even if `ug` or the provisioning package is missing and
adds `-DryRun`, `-PurgeAgentSettings`, and `-RemoveMdmTools`). For local developer installations
with user-owned machine backups, run `ug revert` interactively first before running the uninstall
script. If the
device is managed by an MDM provisioning policy, remove it from that policy's scope first so a later
check-in does not reinstall `ug`. Run as root on macOS or as Administrator/SYSTEM on Windows.
Preview the operation first:

```bash
sudo ./macos-uninstall.sh --dry-run --all-users
sudo ./macos-uninstall.sh --all-users
```

```powershell
.\windows-uninstall.ps1 -DryRun -AllUsers
.\windows-uninstall.ps1 -AllUsers
```

By default the scripts run `ug revert`, sweep ug-owned files and the Codex telemetry service, remove
`ug` and legacy `ucode`, and leave companion tools installed. macOS reverts each selected user and
also runs a separate root revert. Windows reverts and cleans the machine plus the invoking elevated
user's own profile; when running as `SYSTEM` (for example via Intune), it delegates per-user revert
and cleanup to a one-shot Limited-token scheduled task running as each target user (`Interactive`
for logged-on users, `S4U` for logged-off users). If a user-context task cannot run and the profile
still holds UG state, the `ug` runtime is retained (unless `-PurgeAgentSettings` is set) so that
user can revert under their own session.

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
  `-PurgeAgentSettings` is explicitly passed (on macOS, user-owned `~/.ucode/managed-backups/manifest.json`
  from bare `ug configure` is still preserved if revert did not succeed, even under purge).

| macOS option | Windows parameter | Effect |
| --- | --- | --- |
| `--dry-run` | `-DryRun` | Preview without executing changes. |
| `--user NAME` (repeatable) | `-User NAME[,NAME...]` | Select user profiles. |
| `--all-users` | `-AllUsers` | Select all real local user profiles. |
| `--purge-agent-settings` | `-PurgeAgentSettings` | Delete all listed user-authored agent settings (Claude/Codex/Copilot/Gemini/Cursor configs, skills, Claude-3p profiles, `.ucode` backups, VS Code extension) and any **fully UG-owned** machine-managed Claude/Codex policy files (mixed policies with non-UG admin keys are preserved and reported as failures so the runtime stays intact). |
| `--skip-revert` | `-SkipRevert` | Do not run `ug revert`. |
| `--remove-mdm-tools` | `-RemoveMdmTools` | Also remove MDM companion tools (on macOS, symlinks into `/usr/local/unity-gateway` and global npm `@anthropic-ai/claude-code`/`@openai/codex` under `/usr/local`; on Windows, requires a ug deployment marker inside `-Prefix`). |
| `--help`, `-h` | — | Show macOS usage. |
| — | `-Prefix PATH` | Override the Windows installation prefix (default `%ProgramW6432%\UnityGateway`). |

Without user selection, macOS uses `SUDO_USER` or the console user; Windows uses the elevated user,
or all real local profiles when running as `SYSTEM`. For unattended macOS MDM policies
(where no console user may be logged in), pass `--all-users` so remaining user
profiles do not cause the runtime to be retained. If no users are found, the scripts warn and clean
only machine-wide files. `--user` and `--all-users` (or their Windows counterparts) are mutually
exclusive. Jamf passes its three standard arguments before any macOS script options; unlike
provisioning, the uninstall script needs no credentials or workspace parameters.

`--purge-agent-settings` / `-PurgeAgentSettings` does not remove other agent applications or foreign
Claude Desktop MDM policies owned by another deployment. `--remove-mdm-tools` on macOS leaves
standalone binaries whose provenance cannot be established; Windows leaves shared Git and execution
policy unchanged.
