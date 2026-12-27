# Deploy the Unity Gateway Daemon on macOS with Jamf Pro (Prototype)

This guide deploys the standalone Unity Gateway daemon on managed Macs using **one Jamf Pro script and one required parameter** (your workspace URL). No Service Principal client ID or secret is ever stored in Jamf or passed on the command line.

## How it works (Lazy Gating + Periodic Expiry)

1. Jamf Pro runs `macos-daemon-install.sh` once as `root` with Parameter 4 set to your workspace URL.
2. The script creates a non-login `_ugwriter` system account (disabled password, `/usr/bin/false`) with narrow ACLs on the agent policy directories (and a single-file ACL on `/Library/Managed Preferences/com.anthropic.claudefordesktop.plist` when no competing MDM profile exists), writes a root-only `/private/etc/unitygateway-daemon/daemon.json`, installs `com.databricks.ugwriter` (`LaunchDaemon`), `com.databricks.ugagent` (`LaunchAgent` in standby `--watch-desktop` mode), and `com.databricks.ugmenubar` (`LaunchAgent` showing a Databricks icon in the macOS top menu bar), installs secret-free pre-login deny baselines, and adds `/etc/zshrc` & `/etc/bashrc` aliases for `claude` and `codex`.
3. **Inactive at macOS login:** When the developer logs into their Mac, **no browser sign-in prompt pops up**. Both services stay quietly in standby until the developer actually tries to use an AI tool—or clicks the Databricks icon in the top menu bar to sign in, refresh config, or sign out manually.
4. **CLI launch (`claude`, `codex`, `ug claude`, `ug codex`):** When unconfigured or expired, `ug` pauses the launch, opens Databricks OAuth in the browser, sends the short-lived access token to `_ugwriter` to write the elevated managed files, and then launches the CLI.
5. **Desktop launch (Claude Desktop, Codex Desktop):** When unconfigured or expired, `com.databricks.ugagent` catches the app launch, immediately quits/blocks it (while pre-login deny baselines prevent external inference), prompts Databricks browser sign-in, calls `_ugwriter` to update the managed files (including Claude Desktop's plist in place), and relaunches the app automatically.
6. **Periodic expiry (`Parameter 9`, default 24 hours):** Once `session_ttl_seconds` elapses, `_ugwriter` actively restores the secret-free pre-login deny baselines and marks the session `expired`. The next CLI or Desktop AI launch requires fresh Databricks sign-in and resync before launching.

## Prerequisites

- Apple Command Line Tools (`git` and `swiftc`) installed on target Macs (used to install `unity-gateway` from git and compile the prototype menu bar item; a GA release would ship a prebuilt universal signed binary).
- Target agents (`claude`, `codex`, Claude Desktop, Codex Desktop) installed via your organization's normal software packages.
- For production security hardening, pre-install `uv` and the Databricks CLI via your organization's signed Jamf `.pkg` policies (the script skips remote downloads when those binaries already exist) and pin Parameter 7 to a reviewed release tag or commit SHA.

## Jamf Pro Setup (3 steps)

### 1. Upload the script

1. In Jamf Pro, go to **Settings > Computer Management > Scripts > New**.
2. Name it `Unity Gateway Daemon Install` and paste `scripts/mdm/macos-daemon-install.sh`.
3. Under **Options**, label the script parameters:
   - **Parameter 4:** `Workspace URL` (required, e.g. `https://dbc-xxxx.cloud.databricks.com`)
   - **Parameter 5:** `Agents` (optional, default `claude,codex`)
   - **Parameter 6:** `Expected User Email` (optional, leave blank to allow any user in the workspace)
   - **Parameter 7:** `Unity Gateway Git Ref` (optional, pin to a release tag or commit SHA)
   - **Parameter 8:** `Bind First User` (optional, `true` or `false`, default `false`)
   - **Parameter 9:** `Session TTL Seconds` (optional, default `86400` = 24h; `0` disables expiry; set e.g. `300` for 5-minute expiry testing)

### 2. Create the policy

1. Go to **Computers > Policies > New**.
2. Set **Trigger** to **Enrollment Complete** and **Recurring Check-in**, and **Execution Frequency** to **Once per computer**.
3. Under **Scripts**, add `Unity Gateway Daemon Install` and fill in **Parameter 4** with your workspace URL (and Parameter 9 if you want a custom expiry TTL).
4. Scope to a pilot Mac group first, then save.

### 3. Verify on a Mac

```bash
# 1. Confirm LaunchDaemon is running as _ugwriter and LaunchAgent is in standby
sudo launchctl print system/com.databricks.ugwriter | head -25
/usr/local/unity-gateway/tools/unity-gateway/bin/python -I -m ucode.daemon.agent --status
# Expected before first AI launch: status=signed_out (zero browser prompts at OS login)

# 2. Run `claude` or `codex` (or open Claude Desktop / Codex Desktop):
#    - Launch pauses (Desktop app closes), browser opens for Databricks login,
#      _ugwriter applies elevated managed configs, and the app launches automatically.

# 3. Check status after launch:
/usr/local/unity-gateway/tools/unity-gateway/bin/python -I -m ucode.daemon.agent --status
# Expected: status=ready user=<email> expires_at=<UTC timestamp>
```

## Security Pre-Flight Summary (for InfoSec Review)

- **No shared secrets:** Zero Service Principal credentials in Jamf policies, logs, or process lists.
- **Runtime privilege:** Runs as dedicated non-login `_ugwriter` account (`Password='*'`, `AuthenticationAuthority=';Disabled;'`, `UserShell=/usr/bin/false`, `NFSHomeDirectory=/var/empty`), never as `root` after installation.
- **Isolated admin config:** `/private/etc/unitygateway-daemon/daemon.json` sits in its own root-only directory with no `_ugwriter` ACL, so the daemon cannot modify, unlink, or replace its own configuration.
- **Exact `_ugwriter` write targets:**
  - `/Library/Application Support/ClaudeCode/managed-settings.json` and nested `ucode-plugins/` subdirectories
  - `/private/etc/codex/requirements.toml`, `config.toml`, `managed_config.toml`, `ug-model-catalog.json`
  - `/private/etc/unitygateway/managed-settings.json`, `agents-state.json`
  - `/Library/Managed Preferences/com.anthropic.claudefordesktop.plist` (single-file ACL only, updated in place; never a directory ACL on `/Library/Managed Preferences`)
  - `/private/var/run/unitygateway/writer.sock` (IPC socket)
  - `/Library/Application Support/UnityGateway/writer-state.json` (non-secret status, `expires_at_epoch`, and optional `bound_user`)
  - `/Library/Logs/UnityGateway/` (daemon logs; never logs tokens)
- **IPC boundary:** Only accepts `refresh(access_token)`, `status()`, and `sign_out()`. Both client and server verify kernel peer UIDs (`LOCAL_PEERCRED`). Never reads files under `/Users`.
- **Clean uninstall / machine reassignment:**
  - Uninstall daemon, plists, ACLs, shell aliases, and `_ugwriter`: `sudo ./scripts/mdm/macos-daemon-uninstall.sh` (or Jamf Parameter 4 = `uninstall`)
  - Uninstall and remove managed policy files too: `sudo ./scripts/mdm/macos-daemon-uninstall.sh --purge-policies`
  - Clear bound user and restore pre-login deny baselines before reassigning a laptop: `sudo ./scripts/mdm/macos-daemon-uninstall.sh --reset-user`
