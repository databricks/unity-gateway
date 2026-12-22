# Deploy Unity Gateway with Microsoft Intune

Use this walkthrough to deploy the Windows provisioning script to one enrolled device as an
Intune Win32 app. Prepare the package on a Windows computer, which can be different from the
deployment device. Intune runs the installer as SYSTEM; developers use their own Databricks OAuth.

## Before you start

- Enroll a Windows 11 Pro, Enterprise or Education x64/ARM64 device in Intune. Have permission to
  create Win32 apps and device groups. Keep an administrator account available for recovery;
  removing administrator access from your only account is not part of this procedure.
- Install Claude Code and Codex on the device, or plan to rerun provisioning after you do. The
  script installs `uv`, `ug` and the Databricks CLI only; it does not install the agents or
  Node.js. Native installers don't need Node.js. npm installs (for example npm-distributed Codex) and
  `npx`-based stdio MCP servers do. Provisioning writes the agents' settings files whether or not
  they are installed and issues a missing-install warning per missing agent. Codex can also warn
  separately about a static model list or deferred ChatGPT relay sign-in. Codex's static model list,
  Claude plugin setup and replacing an existing native MCP entry need the agent CLI and finish on the next
  provisioning run after it is installed, so install the agents before provisioning. The script sees only agents on SYSTEM's PATH, so an
  agent installed outside it doesn't count. To have bare `codex` enforce the static model list, install Codex
  in a machine-wide location on the system PATH; otherwise `ug codex` still applies it, and a list an
  earlier run enforced is dropped. A developer's
  `ug claude` or `ug codex` still tries to install a missing agent with `npm install -g`, which
  needs Node.js and npm.
- Publish a workspace configuration with Claude Code and Codex and models for both. The
  provisioning service principal needs workspace access and access to the configured models,
  MCP servers and skills. Generate a dedicated OAuth secret with the
  `ai-gateway:read unity-catalog:read` scopes.
- Allow the device's SYSTEM account to reach your workspace, GitHub/release-download hosts and
  PyPI. Configure an approved PyPI mirror before packaging if public PyPI is blocked on your
  network. Installing the agents needs their own download hosts, for example `nodejs.org` and
  `registry.npmjs.org` for npm installs.

The example uses a secret argument in Intune. It can appear in management/process logs and app
settings; it is not secure secret injection. Proceed only if your organization permits this
handling, restrict access to the app settings, and use a short-lived dedicated secret. Do not put
credentials in the script/package or share populated commands/logs. An approved runtime credential
source can instead supply `DATABRICKS_CLIENT_SECRET` to the installer process; Intune does not
provide that source or set the variable automatically.

The script does not change the execution policy or add PowerShell profile functions. Developers
launch with `ug claude` and `ug codex`. On re-provisioning, the script removes older marked profile
functions and the legacy UnityGateway npm and Node.js PATH entries. Tell developers to update scripts
and shortcuts and restart their shells: bare agent commands resolve through their own aliases and PATH;
`Get-Command claude` shows which command runs. The old npm/Node.js folders remain on disk and are not
updated; install agents separately on the system PATH before re-provisioning, and install Node.js on
the system PATH if npm-based agents or `npx` MCP servers need it.

## 1. Prepare the package

On the package-building Windows computer, open **Windows PowerShell as administrator** and run:

```powershell
New-Item -ItemType Directory -Force -Path C:\UGPackage, C:\UGTools, C:\UGOutput | Out-Null
Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/databricks/unity-gateway/main/scripts/mdm/windows-provision.ps1' -OutFile C:\UGPackage\windows-provision.ps1
Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/microsoft/Microsoft-Win32-Content-Prep-Tool/master/IntuneWinAppUtil.exe' -OutFile C:\UGTools\IntuneWinAppUtil.exe
```

This downloads the installer from `main`. These commands prepare files; do not run the provisioning
script manually when testing Intune delivery.

If your network requires package mirrors, edit `C:\UGPackage\windows-provision.ps1` before the
next step. Add process settings below `$ErrorActionPreference = 'Stop'`, after the `param(...)`
block, using your organization's approved endpoints:

```powershell
$env:UV_DEFAULT_INDEX = 'https://<approved-pypi-host>/simple'
```

Omit that setting when public PyPI is reachable. Do not include proxy passwords in the
package. Keep `C:\UGPackage` limited to `windows-provision.ps1`; the preparation tool packages
that folder's contents.

## 2. Build the .intunewin file

```powershell
& C:\UGTools\IntuneWinAppUtil.exe -c C:\UGPackage -s windows-provision.ps1 -o C:\UGOutput -q
if ($LASTEXITCODE -ne 0) { throw "Packaging failed: $LASTEXITCODE" }
Get-Item C:\UGOutput\windows-provision.intunewin
```

The output is `C:\UGOutput\windows-provision.intunewin`. Keep the output and tool folders outside
the package source. If uploading from another computer, transfer this file to that computer.

## 3. Create a one-device group

In the [Intune admin center](https://intune.microsoft.com):

1. Open **Devices > All devices** and note the target device's name. `hostname` in its Windows
   terminal also shows the computer name.
2. Open **Groups > All groups > New group** in the main navigation.
3. Set **Group type: Security**, **Group name: Unity Gateway Windows pilot**, and
   **Membership type: Assigned**.
4. Add only the target **device**, not the user account, as a member. Create the group.

## 4. Upload the Win32 app

1. Open **Apps > All apps > Create**. Choose **Windows app (Win32)** and click **Select**.
2. Click **Select app package file**, upload `windows-provision.intunewin`, and click **OK**.
3. Set **Name: Unity Gateway Windows pilot**, **Description: Unity Gateway Windows pilot**,
   and **Publisher: Databricks**. Click **Next**.

## 5. Set the Program fields

Choose **Command line** as the installer type if the selector appears. In **Install command**,
replace `<workspace-url>`, `<client-id>`, and `<client-secret>`:

```text
C:\Windows\Sysnative\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\windows-provision.ps1" -Workspace "<workspace-url>" -ClientId "<client-id>" -ClientSecret "<client-secret>"
```

To provision a workspace configuration override, append `-Principal "<user-email-or-username>"`
or `-Group "<group1,group2>"` to the install command, or set `UG_PRINCIPAL` or `UG_GROUPS` in the
process environment. They are mutually exclusive: the script stops when both are set. With
neither, the device gets the base configuration. All matching overrides compose onto the base configuration in top-down priority order, and
earlier entries win conflicts. The provisioning fails if the gateway can't resolve the overrides.

The workspace URL is the complete `https://` origin without a trailing path. Enter the populated
command only in Intune. This command installs the latest Unity Gateway release from PyPI. **For production fleets, pin a
version**: releases ship daily and the script installs as SYSTEM — pass `-UgVersion <version>`
(0.2.11 or later, for example `-UgVersion 0.2.11`). To install a git ref (tag or commit)
rather than a PyPI release, pass `-UgRef <ref>` and package the script from that ref; the ref must
include `windows-provision.ps1`.

For an Anthropic subscription relay, MDM pins Claude's base URL to
`http://127.0.0.1:24863/claude-subscription-relay`. Launch with `ug claude`: it
prompts for subscription sign-in when needed. Bare `claude` doesn't start the relay, so it reaches
the gateway only while a `ug claude` session of the same user is open; otherwise its requests fail
to connect. Overlapping launches by the same user, workspace and provider share one on-demand relay. Closing or killing the first
launcher leaves other sessions running; the last launcher disconnect stops the relay and
frees the port. Each request keeps its own subscription credentials and request tags.
UG verifies the helper before joining; an unrelated port owner causes a safe launch error.
Close existing sessions before switching workspace, profile or provider.

For **Uninstall command**, use:

```text
C:\Windows\Sysnative\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -File "C:\Program Files\UnityGateway\windows-provision.ps1" -Uninstall
```

Both commands assume the Windows drive is `C:`. The uninstall field does not expand environment
variables. `Sysnative` selects 64-bit PowerShell when launched by the 32-bit Intune management
process.

| Setting | Value |
| --- | --- |
| Install behavior | **System** |
| Installation time required | **60 minutes** |
| Device restart behavior | **No specific action** |
| Allow available uninstall | **No**, if shown, for the pilot |
| Return codes | Leave defaults |

Click **Next**. On **Requirements**, select the architecture for the test device (x64 or ARM64,
where listed) and a Windows 11 minimum version that it meets. Leave optional resource rules unset.

## 6. Add detection and assign

On **Detection rules**, select **Manually configure detection rules > Add > File**:

| Field | Value |
| --- | --- |
| Path | `C:\Program Files\UnityGateway` |
| File or folder | `provisioned.json` |
| Detection method | **File or folder exists** |
| Associated with a 32-bit app on 64-bit clients | **No** |

The marker is written after configure, permission repair and legacy profile cleanup finish. If it already
exists, Intune can consider the app installed without running the new package. This initial-pilot
rule does not detect software versions or schedule configuration refreshes.

1. Save the rule. Add nothing on **Dependencies** or **Supersedence** for this pilot. The script
   installs `uv`, `ug` and the Databricks CLI itself, but not the agents; deploy those separately.
2. On **Assignments**, under **Required**, add **Unity Gateway Windows pilot**.
3. Leave **Available** and **Uninstall** empty. Do not select **All users** or **All devices**.
4. Review the summary and click **Create**.

## 7. Sync and check installation

1. Open **Devices > All devices > your device > Sync**. Keep the device online.
2. Open **Apps > All apps > Unity Gateway Windows pilot > Device install status**.
3. Wait for **Installed**. The device Sync pane is not the app's installation status, and a sync
   request does not guarantee an immediate installation.

On the target device:

```powershell
Test-Path 'C:\Program Files\UnityGateway\provisioned.json'
Get-Content 'C:\Program Files\UnityGateway\provisioned.json'
```

Expect `True`, your workspace, and the requested `ugRef` in the marker. For this example, `ugRef`
is the literal branch name `main`, not the resolved commit. If Intune reports failure, stop and
inspect logs instead of installing manually over the failed attempt.

## 8. Restart and verify as a developer

Restart Windows or sign out and back in. Opening a new tab in an existing terminal can retain a
stale PATH and prevent it from finding `ug`.

Open normal, non-elevated **Windows PowerShell**:

```powershell
Get-Command ug, claude, codex | Select-Object Name, Source, CommandType
```

Expect `ug` under `C:\Program Files\UnityGateway\bin`; `claude` and `codex` resolve from the
developer's aliases and PATH. Run `ug claude`, sign in to Databricks as the developer if prompted,
and complete a prompt. Exit and test `ug codex` separately. That is the full Unity Gateway launch:
model discovery, tracing, smart routing, and per-user MCP servers and skills. Bare native agent
binaries that honor the machine-wide settings route through the gateway but skip those launch
features (with a subscription relay policy, bare `claude` needs an open `ug claude` session).

On a device provisioned against a published workspace configuration (step 1 of the
[README](README.md#1-publish-the-workspace-configuration)), plain `ug` launches skip the
OS-managed writes automatically, so developers set no environment variable. On a device provisioned
while the workspace had no published configuration, set `$env:UG_SKIP_OS_SETTINGS = '1'` before
`ug claude` or `ug codex` until the next provisioning run.

Verify the configured models, MCP servers and skills before expanding the device group. Keep a
separate recovery administrator; do not demote your only administrator to test ordinary-user launches.

To rotate the provisioning secret, generate a new secret and replace the `-ClientSecret` argument in
the app's **Properties > Program > Edit > Install command**. If you use a runtime credential source
instead, update the secret there. Complete a provisioning run on a pilot device with the new secret
before deleting the old secret. Changing the install command does not rerun provisioning on devices
already detected as installed; to test rotation on an installed device, use a deployment revision
with version-aware detection. Developer sessions use their own OAuth.

## Troubleshooting

Intune logs are under `C:\ProgramData\Microsoft\IntuneManagementExtension\Logs`.
Start with `AppWorkload.log` and `AppActionProcessor.log`. Redact credentials, populated commands,
Authorization headers and tokens before sharing excerpts. Those logs may show only an installer
exit code, not PowerShell stderr.

| Symptom | Next check |
| --- | --- |
| `0x80070001` with `lpExitCode 1` | PowerShell failed; this is not a specific PyPI diagnosis. Check which shared tools exist and collect the script error before retrying. Do not map code 1 to success. |
| uv exists but ug does not | Check Git/PyPI reachability as SYSTEM and approved mirrors. Edit the package source and rebuild if settings need to change. |
| `PermissionError` reading `ucode/managed_replace.sh` | Check the packaged script includes `Set-SharedReadAccess`. Standard users need RX, not write access; re-running that installer reapplies the permissions. |
| Codex reports missing bundled models and its `.cmd` says Node is unrecognized | An npm-installed Codex needs Node.js, which the script no longer installs. Install Node.js or use a native Codex install, then rerun provisioning. |
| `ug configure` warns an agent wasn't found and only its settings files were written | Install the agent, then rerun provisioning so the steps that need its CLI finish. |
| The app shows Installed but never ran | Check whether the marker already existed before assignment. |

To retry with a changed script, rebuild the package on the packaging computer and upload the new
`.intunewin` in the app's **Properties > App information > Edit > Select file**, then save and sync
the target. Check the new attempt in **Device install status**; do not assume sync alone retried it.
An already-present marker can prevent reinstalling an updated package.

## Updates and removal

For fleet updates, pilot a revised package, version-aware detection and supersedence. Existing
Git/uv/CLI installations are reused. Rerunning provisioning removes the `claude` and `codex`
profile functions that older script versions added; it leaves Node.js and npm that earlier runs
installed and does not reset an execution policy they changed. The script is not a general
dependency updater. An administrator installing or upgrading shared
packages outside this script can introduce private permissions again; rerun provisioning to reapply
shared-runtime RX.

Remove the Required assignment before assigning Uninstall, and close running agents. The script
runs `ug revert` before removing its shared runtime, plus the profile blocks, PATH entries and
Node.js/npm directories that older script versions created. It leaves Git, any execution policy
change and individual users' Databricks credentials alone. Do not delete the runtime
before reverting managed settings, which can reference its absolute path.

References: [Win32 app settings](https://learn.microsoft.com/en-us/intune/app-management/deployment/add-win32)
and [Content Prep Tool](https://learn.microsoft.com/en-us/intune/app-management/deployment/create-win32-package).
