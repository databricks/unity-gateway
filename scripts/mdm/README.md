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
Close existing sessions before switching workspace, profile or provider.

Machines with this relay policy reserve port `24863` for Claude. If an older UG background
service has clients on that port, close those clients and run `ug revert` as the affected user.
Unset `UG_BACKGROUND_SERVICE_PORT` and its older name `UG_LOGIN_SERVICE_PORT`, or choose
a different port, then rerun `ug configure` to write the new client URLs.

## 2. Choose your platform

| Platform | Provisioning script | Uninstall script | Deployment instructions |
| --- | --- | --- | --- |
| macOS | [macos-provision.sh](macos-provision.sh) | [macos-uninstall.sh](../uninstall/macos-uninstall.sh) | [Jamf Pro setup](macos-setup.md) |
| Linux | [linux-provision.sh](linux-provision.sh) | — | [Linux](#linux) below |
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

## Codex Smart Routing Hooks

An administrator-run `ug configure --global` also provisions UG's fixed smart-routing
handlers in Codex's native `requirements.toml`. This applies with or without a published
workspace configuration, even when routing is not the workspace default, so a subsequent
`ug codex --enable-smart-routing` can use them. Routed launches require Codex 0.171.0 or
newer through UG's existing version gate.

Codex recognizes these handlers as administrator-managed: they do not need a separate
`/hooks` approval. UG does not approve any user/project hooks, write hook trust records,
or relax `allow_managed_hooks_only` or an administrator's `features.hooks` requirement.
Other managed hook entries and unrelated policy
fields are preserved by the hook provisioner. Published workspace configuration retains
its existing ownership rules for non-hook settings.

Only explicit `--global` setup may install these handlers. Bare configure, `--user`,
`UG_SKIP_OS_SETTINGS`, and dry runs do not provision them. UG requires an already
elevated process and a protected shared UG/Python installation, including importable
dependencies and the Databricks CLI. A user-owned or writable runtime (including an
editable checkout), a linked policy path, or an unknown ownership record is refused
with a warning. Unsupported
or unmanaged installations retain Codex's normal hook trust behavior.

Handlers contain fixed isolated Python entry points, not workspace-specific shell
commands. Validated workspace/profile/model data lives only in the private routing
session directory. The hook checks the launched Codex process (including supported
Node/cmd wrappers) before using it. Direct launches, nested non-UG Codex processes,
and routing-off launches do not activate managed routing. Session routing controls
continue to apply. A managed launch omits UG's session-injected hooks to avoid running
both sets. No background service or extra runtime is installed.

Repeat global setup updates the same entries and ownership journal,
`ug-routing-hooks.json`, beside `requirements.toml`. Interrupted updates retain both
hook definitions for retry, including older release shapes; foreign handlers are retained.
Administrator-run `ug revert` removes the recorded UG handlers and journal. An
unprivileged revert warns and leaves machine policy for an administrator to remove.
Removing Codex from a selected published global configuration also removes UG's handlers.
When `--preserve-sessions` defers requirements, the file and hook journal stay unchanged
until a subsequent global configure without that option. Published revert retains external
hooks and their trust restrictions.

Linux native policy discovery and execution have an offline probe in
`scripts/validate_codex_admin_hooks.py`; see [validation](../../docs/codex-managed-hooks.md).
macOS and Windows publication/process-binding paths have component coverage only and
still require native-host validation before fleet rollout. These checks do not establish
live gateway routing or a completed model task.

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

## Uninstall

Remove the device from the MDM provisioning policy's scope first so a later check-in does not
reinstall `ug`, then run the standalone uninstall script in [scripts/uninstall/](../uninstall/README.md):

- macOS (Jamf / `root`): [scripts/uninstall/macos-uninstall.sh](../uninstall/macos-uninstall.sh)
- Windows (Intune `SYSTEM` / Administrator): [scripts/uninstall/windows-uninstall.ps1](../uninstall/windows-uninstall.ps1) (or the bundled `windows-provision.ps1 -Uninstall` command)

See [scripts/uninstall/README.md](../uninstall/README.md) for all options (`--dry-run`,
`--purge-agent-settings`, `--skip-revert`, `--remove-mdm-tools`, `--all-users`), fallback behavior,
and recovery-state retention rules.
