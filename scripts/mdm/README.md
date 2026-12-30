# Deploy Unity Gateway with MDM

Use mobile device management (MDM) to install Unity Gateway on a pilot device, apply the
workspace's coding-agent configuration, and let developers sign in with their own accounts.
The provisioning scripts install the latest Unity Gateway release from PyPI by default.
**For production fleets, pin a version**: releases ship daily, and the scripts install as root or
SYSTEM, so pin the release your fleet has been validated on. Edit the `UG_VERSION` default in the
macOS script before uploading it to Jamf, set `UG_VERSION` when running the Linux script, or pass
`-UgVersion <version>` on Windows:

```bash
# Linux (macOS: edit the UG_VERSION default; Windows: pass -UgVersion <version>)
sudo env UG_VERSION=0.2.3 bash linux-provision.sh _ _ _ https://myws.cloud.databricks.com "$CLIENT_ID" "$CLIENT_SECRET"
```

To install a specific git ref (tag or commit) instead, use `UG_REF` / `-UgRef` the same way. The two
are mutually exclusive; setting both fails the provisioning run.

## 1. Publish the workspace configuration

Enable Claude Code and Codex in your workspace's coding-agent configuration and select models
that the provisioning service principal can access. Grant it the required access to configured
MCP servers and skills as well. Use a dedicated OAuth secret with the `ai-gateway:read` and
`unity-catalog:read` scopes for provisioning, not a developer's credentials.

For an Anthropic subscription relay, `ug configure --global` sets Claude's managed base URL to
`http://127.0.0.1:24863/claude-subscription-relay`, omits the gateway `apiKeyHelper`, and clears
Anthropic API-key settings. Developers run `ug claude` (or the installed `claude` alias). It
prompts for Claude subscription sign-in when needed and lazily starts or joins one local
relay for the same user, workspace and provider. Overlapping sessions survive the first
launcher closing or being killed. The last launcher disconnect stops the helper and frees
the port; no always-on service is installed. Requests retain their own subscription
credentials and tags, and the helper refreshes the developer's Databricks token. UG verifies
helper ownership before joining and refuses unrelated port owners without sending credentials.
Close existing sessions before switching workspace, profile or provider. The provider is set with
`models.model_provider_service` in the published configuration; see
[Model provider services](../../docs/admin-managed-settings-reference.md#model-provider-services).
A later change to the provider needs a new managed run, because a plain `ug configure` leaves the
machine-wide files alone.

Machines with this relay policy reserve port `24863` for Claude. If an older UG background
service has clients on that port, close those clients and run `ug revert` as the affected user.
Unset `UG_BACKGROUND_SERVICE_PORT` and its older name `UG_LOGIN_SERVICE_PORT`, or choose
a different port, then rerun `ug configure` to write the new client URLs.

## 2. Choose your platform

| Platform | Provisioning script | Uninstall script | Deployment instructions |
| --- | --- | --- | --- |
| macOS | [macos-provision.sh](macos-provision.sh) | [macos-uninstall.sh](../uninstall/macos-uninstall.sh) | [Jamf Pro setup](macos-setup.md) |
| Linux | [linux-provision.sh](linux-provision.sh) | [linux-uninstall.sh](../uninstall/linux-uninstall.sh) | [Linux](#linux) below |
| Windows | [windows-provision.ps1](windows-provision.ps1) | [windows-uninstall.ps1](../uninstall/windows-uninstall.ps1) | [Intune Win32 setup](windows-setup.md) |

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
| Override user (optional) | Policy parameter 7 | `-Principal` or `UG_PRINCIPAL` |
| Override groups (optional) | Policy parameter 8 | `-Group` or `UG_GROUPS` |

Parameters 7 and 8 (`-Principal` and `-Group`) choose which of the workspace configuration's
overrides the machine receives, as `ug configure --principal` and `--group` do. Set at most one:
a user email or username, or a comma-separated list of group names. All matching
overrides compose onto the base configuration in top-down priority order, and earlier
entries win conflicts. With neither, the machine gets the base configuration.
The provisioning fails if the gateway can't resolve the overrides.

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

When a published Codex configuration enables smart routing, global configure publishes fixed UG hooks in native
`requirements.toml`. The UG Python installation and Databricks CLI must be administrator-owned
and protected from ordinary-user writes. The CLI must be a native binary in the shared runtime,
`/usr/local/bin`, `/usr/bin`, or `/opt/homebrew/bin` (Windows: `UnityGateway/bin`). Configure
fails if the runtime is unsafe. Published administrator hooks and hook restrictions remain in
force. On a workspace-routed launch, if policy disables hooks or UG cannot validate them, UG
warns and starts Codex with smart routing off for that session. Reconfigure rebuilds this file from
the current published configuration, and `--preserve-sessions` defers changes to it.

The managed spawn hook also routes eligible Codex Desktop subagents on the configured gateway. No employee setup or
per-user hook approval is needed. The managed catalog enables plaintext subagent tools in code
mode for eligible v2 models. If the router cannot select a model, Codex keeps its normal delegation
behavior. The managed hook routes Desktop-originated sessions only; Codex CLI sessions use their
existing launch path. Restart Desktop and open a new chat after the policy changes.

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
secret, optional `$7` override user and `$8` override groups, mutually exclusive; `$1`-`$3` are
ignored), installs `ug` and the Databricks CLI under `/usr/local`, and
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
# To pin a release version, pass UG_VERSION through sudo explicitly:
sudo env UG_VERSION=0.2.3 bash linux-provision.sh _ _ _ https://myws.cloud.databricks.com "$CLIENT_ID" "$CLIENT_SECRET"
```

The client secret is visible to other local users in the process list while the script runs, as
with any tool that passes it as an argument. The service principal setup in
[macos-setup.md](macos-setup.md) applies unchanged.

[linux-uninstall.sh](../uninstall/linux-uninstall.sh) removes what this script installs: the alias
blocks from the four rc files, machine-wide settings under `/etc/unitygateway/`, `/etc/claude-code/`,
`/etc/codex/` and `/etc/kilo/`, and the `ug` runtime under `/usr/local/unity-gateway`. The device-wide
Copilot policy is cleared by trusted machine revert or, with `--purge-agent-settings`, removal of a
fully UG-owned policy; user-owned background-service state is not used to strip it. With
`--remove-mdm-tools` the script also uninstalls npm-installed Claude Code and Codex plus the shared
Node.js under `/usr/local/unity-gateway/node`, only when both `/usr/local/lib/node_modules` and
`/usr/local/unity-gateway/node/lib/node_modules` and their scoped directories are safe to inspect
and no unrelated packages remain. Both uninstall modes preserve the standalone Databricks CLI and
`uv` / `uvx` installed by the provisioning script.

## Uninstall

Remove the device from the MDM provisioning policy's scope first so a later check-in does not
reinstall `ug`, then run the standalone uninstall script in [scripts/uninstall/](../uninstall/README.md):

- macOS (Jamf / `root`): [scripts/uninstall/macos-uninstall.sh](../uninstall/macos-uninstall.sh)
- Linux (MDM / configuration management / `root`): [scripts/uninstall/linux-uninstall.sh](../uninstall/linux-uninstall.sh)
- Windows (Intune `SYSTEM` / Administrator): [scripts/uninstall/windows-uninstall.ps1](../uninstall/windows-uninstall.ps1) (or the bundled `windows-provision.ps1 -Uninstall` command)

See [scripts/uninstall/README.md](../uninstall/README.md) for all options (`--dry-run`,
`--purge-agent-settings`, `--skip-revert`, `--remove-mdm-tools`, `--all-users`), fallback behavior,
and recovery-state retention rules.
