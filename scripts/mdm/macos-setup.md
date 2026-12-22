# Set up Unity Gateway on Macs with an MDM

This is the supported way to deploy Unity Gateway with an MDM. This guide is for macOS systems. Its steps use Jamf Pro; other macOS MDMs need the same
piece: a script that runs as root with the workspace URL, client id and secret as its fourth to
sixth arguments.

The setup installs `ug` and the Databricks CLI on managed Macs, and installs your workspace's
coding-agent policy machine-wide. It does not install Claude Code, Codex or Node.js; install the
agents separately. Users then run `ug claude` and `ug codex` through Unity Gateway with no sudo,
signing in with their own Databricks account.

A service principal is used only while the Jamf policy runs, to download the workspace policy.
The script installs the latest Unity Gateway release from PyPI. **For production fleets, pin a version**: releases ship daily and the script installs as root. To pin, edit the script's `UG_VERSION` line
before uploading `macos-provision.sh` to Jamf; Jamf policy parameters do not set script environment
variables.

## How it works

1. A Jamf policy runs `macos-provision.sh` as root, with the workspace URL and the service
   principal's client id and secret as policy parameters.
2. The script installs `ug` and the Databricks CLI under `/usr/local`, exchanges the credentials
   for a short-lived token, and runs `ug configure --global --mdm --agents claude,codex
   --skip-installs`. That installs no agents; it issues a missing-install warning per missing agent
   that it is writing that agent's settings files only. It installs the workspace policy at `/etc/unitygateway/managed-settings.json`
   and records `mdm_os: Mac` for MDM telemetry. Neither the credentials nor the token are written
   to disk.

   `ug` must be installed in a shared path such as `/usr/local/bin`, not under root's home
   directory: `ug configure` records the absolute path to `ug` in the machine-wide agent settings,
   and every developer's agent runs it from there to authenticate.
3. The script adds no shell aliases. Developers launch with `ug claude` or `ug codex`: the launch
   reads the installed policy, writes only the developer's own settings, and authenticates as the
   developer. Rerunning the policy removes the `claude` and `codex` aliases that older script
   versions added to `/etc/zshrc` and `/etc/bashrc`. Before rerunning, tell developers to update
   scripts and shortcuts to use `ug claude` and `ug codex` for the full Unity Gateway launch. Bare
   commands in new shells resolve through their own aliases and PATH; `command -v claude` shows which
   command runs.

## Before you start

**Databricks workspace**

- Unity Gateway coding agents are configured for the workspace, on its Coding agents page
  (`/ml/ai-gateway/governance/coding-agents`), with Claude Code, Codex or both enabled. Claude Code
  needs Claude models (`system.ai.claude-*`); `ug configure` fails if no enabled agent has models it
  can use.
- You can create a service principal and an OAuth secret for it (workspace admin).

**Macs**

- macOS 12 or later, enrolled in Jamf Pro.
- Network access to the workspace URL, PyPI (`pypi.org`, `files.pythonhosted.org`), GitHub
  (`github.com`, `raw.githubusercontent.com`) and `astral.sh`. Check DNS or proxy blocklists for
  these. Installing the agents needs their own download hosts, for example `registry.npmjs.org`
  and `nodejs.org` for npm installs.
- The Command Line Tools, or permission for the script to install them through `softwareupdate`
  (about 1 GB). `uv` needs `git` to install `ug`.
- Claude Code and Codex installed. **Install them before the policy runs**, or rerun the policy
  after installing them: Codex's static model list, Claude plugin setup and replacing an existing
  native MCP entry need the agent CLI and finish on the next run after it is installed. The script
  sees only agents on its own PATH (`/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin`), so an agent
  installed outside it, such as in `~/.local/bin` or Homebrew's `/opt/homebrew/bin`, doesn't count.
  To have bare `codex` enforce the static model list, install Codex in `/usr/local/bin` (for an npm
  install, with Node.js there too); otherwise `ug codex` still applies it, and a list an earlier run
  enforced is dropped.
  Native installers don't need Node.js. npm installs and `npx`-based stdio MCP servers do.

## 1. Create the service principal

1. In the workspace, go to **Settings → Identity and access → Service principals → Add service
   principal → Add new**, and name it, for example, `ug-jamf-provisioning`.
2. On its **Configurations** tab, leave only **Workspace access** enabled. It needs no other
   entitlements: the policy run only reads the coding-agent config and lists models.
3. Grant it access to the models, MCP servers, and skills in the published configuration, including
   the Unity Catalog privileges they need. Without this, `ug configure` finds no models and
   configures no agents.
4. On its **Secrets** tab, choose **Generate secret** with a short lifetime. Under **Scope**, choose
   **Other APIs**, add the `ai-gateway` and `unity-catalog` scopes, and set each to **Read**. Copy
   the client id and secret; you can't view the secret again after you close the dialog.
5. Check that it can see your models. With a token for the service principal:

   ```bash
   curl -sS -H "Authorization: Bearer $TOKEN" \
     https://<workspace>/ai-gateway/anthropic/v1/models | head -c 300
   ```

   An empty `data` list means `ug configure` won't find Claude models for Claude Code.

## 2. Add the script

1. Go to **Settings → Computer Management → Scripts → New** and name it `Unity Gateway provision`.
2. On the **Script** tab, paste `macos-provision.sh`. Copy it from the file (for example
   `pbcopy < macos-provision.sh`) rather than from a browser or chat, which can drop text from long
   lines.
3. On the **Options** tab, label **Parameter 4** `Workspace URL`, **Parameter 5** `Client ID` and
   **Parameter 6** `Client secret`. To provision a specific override, also label **Parameter 7**
   `Override user` and **Parameter 8** `Override groups`.
4. Save.

The script reinstalls `ug` on each run and installs the Databricks CLI only when it's missing.
It installs no agents and no Node.js.

`ug configure --skip-installs` writes the settings files for the agents the workspace enables
whether or not they are installed. For each missing agent it issues a missing-install warning that it
is writing settings files only. Codex can also warn separately about a static model list or deferred
ChatGPT relay sign-in. Steps that need the agent CLI (Codex's static model list, Claude plugin setup,
replacing an existing native MCP entry) finish on the next policy run after the agent is installed.
A nonzero configure exit fails the policy. Installed agents are never upgraded or downgraded under
the flag, and configure warns when an installed version is outside the supported range; the script
does not update the agents or the Databricks CLI.

The flag applies to the policy run only. If a developer runs `ug claude` or `ug codex` and the agent
is missing, the launch still tries to install it for that developer, with `npm install -g` for
Claude Code and Codex, which needs Node.js and npm and fails without them. Install the agents
beforehand.

For an Anthropic subscription relay, MDM pins Claude's base URL to
`http://127.0.0.1:24863/claude-subscription-relay`. Launch with `ug claude`: it
prompts for subscription sign-in when needed. Bare `claude` doesn't start the relay, so it reaches
the gateway only while a `ug claude` session of the same user is open; otherwise its requests fail
to connect. Overlapping launches by the same user, workspace and provider share one on-demand relay. Closing or killing the first
launcher leaves other sessions running; the last launcher disconnect stops the relay and
frees the port. Each request keeps its own subscription credentials and request tags.
UG verifies the helper before joining; an unrelated port owner causes a safe launch error.
Close existing sessions before switching workspace, profile or provider.

Macs provisioned by older versions of the script keep the Node.js, npm and agents that those runs
installed; rerunning the policy does not remove them, and the old `claude` and `codex` aliases in
`/etc/zshrc` and `/etc/bashrc` are removed. To remove the leftovers, see
[scripts/uninstall/](../uninstall/README.md).

## 3. Create the policy

Go to **Computers → Policies → New**:

| Setting | Value |
| --- | --- |
| **General → Trigger** | Recurring Check-in |
| **General → Execution Frequency** | Once every day, to keep the installed policy current |
| **Scripts** | `Unity Gateway provision`, Priority: After, with parameters 4-6 set (below) |
| **Scope** | Your developer Macs; start with one test Mac |

| Parameter | Value |
| --- | --- |
| 4 | Workspace URL, starting with `https://` |
| 5 | The service principal's client id |
| 6 | The service principal's secret |
| 7 | Optional: a user email or username whose workspace configuration overrides apply |
| 8 | Optional: comma-separated group names whose overrides apply. Leave 7 empty when using 8 |

Parameters 7 and 8 are mutually exclusive; the script exits 2 when both are set. With both empty,
the Mac gets the base configuration. All matching overrides compose onto the base configuration in top-down priority order, and earlier entries win conflicts. If the gateway can't
resolve the overrides, the policy fails rather than installing the base configuration.

## 4. Verify on a test Mac

After the policy runs (check the computer's **History → Policy Logs**), as a user, with no sudo.
Check only the agents enabled in your workspace:

```bash
ls -l /usr/local/bin/{ug,databricks}
which claude codex                               # the agents, installed separately
claude --version
codex --version
cat /etc/unitygateway/managed-settings.json      # workspace policy and "mdm_os": "Mac"
grep unity-gateway /etc/zshrc /etc/bashrc        # no output: no UG aliases
ug claude
```

The first launch opens a browser so the developer can sign in to Databricks.

## 5. Tell developers how to launch

Run `ug claude` or `ug codex`. That is the full Unity Gateway launch: model discovery, tracing,
smart routing, and per-user MCP servers and skills. Bare native agent binaries that honor the
machine-wide settings reach Unity Gateway but skip those launch features (with a subscription relay
policy, bare `claude` needs an open `ug claude` session).

On a Mac provisioned against a published workspace configuration (step 1 of the
[README](README.md#1-publish-the-workspace-configuration)), plain `ug` launches skip the
OS-managed writes automatically, so developers set no environment variable and need no sudo. On a
Mac provisioned while the workspace had no published configuration, set `UG_SKIP_OS_SETTINGS=1`
before `ug claude` or `ug codex` until the next policy run.

## Rotate the secret

1. Generate a new secret for the service principal.
2. Update parameter 6 in the policy.
3. Delete the old secret in Databricks once the policy has run on your Macs.

## Troubleshooting

| Policy log shows | Cause |
| --- | --- |
| `Token request to … failed: {"error":"invalid_client"…}` | Wrong client id or secret in parameters 5 and 6, or the secret expired. |
| `Token request … failed: … Scopes … are not assigned to the client` | The secret lacks the `ai-gateway:read` and `unity-catalog:read` scopes. |
| `Token request … failed` with an HTTP 403 page | The workspace blocks the Mac's network (IP access list or private link). |
| `Connection refused` or a timeout fetching PyPI or GitHub | A network or DNS block on the Mac. See the access list in "Before you start". |
| `None of the coding agents enabled by your workspace configuration are available` | No enabled agent has models the service principal can use, for example Claude Code configured with non-Claude models. |
| `could not read Username for 'https://github.com'` | The `ug` repository URL in the script was cut off when pasted. |

## Security notes

- Jamf passes policy parameters to the script as command-line arguments, so **any local user can
  read the client id and secret with `ps` while the script runs**. Jamf admins who can view the
  policy can read them too. The script itself keeps the secret off `curl`'s command line and never
  writes the credentials or the token to disk.
- **Limit the damage of a leak:** give the service principal only workspace access and a
  short-lived secret, and rotate it.
- Don't deliver the credentials in a configuration profile: local users can read
  `/Library/Managed Preferences`.
