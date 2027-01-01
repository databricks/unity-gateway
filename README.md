# Unity Gateway (`ug`)

Unity Gateway runs coding agents through your Databricks workspace. It configures
Codex, Claude Code, Gemini CLI, OpenCode, Kilo, GitHub Copilot CLI, Pi, and Google
Antigravity CLI, and can
register Databricks MCP servers for Cursor Agent.

The command is `ug`. Existing `ucode` commands remain supported, and the Python
package is still named `ucode` for compatibility.

## Requirements

- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/)
- `npm`, when an agent CLI needs automatic installation (not required for
  `ug configure --skip-installs`, which never installs agents)

## Install

```bash
uv tool install unity-gateway
ug --version
ug --help
```

Upgrade later with `ug upgrade` or `uv tool install --reinstall unity-gateway`. If you
installed from `main` and want to keep tracking it, use `ug upgrade --from-git`;
plain `ug upgrade` switches the installation to the latest PyPI release — which can be older
than a `main` build, and behind a cooldown proxy may lag the newest PyPI release.

New releases can take some time to reach environments behind a PyPI proxy with a release
cooldown (for example Databricks' internal PyPI proxy). To install the newest build from
`main` instead:

```bash
uv tool install git+https://github.com/databricks/unity-gateway
```

Behind a TLS-inspection proxy, add `--system-certs` (`--native-tls` on older uv) to either
command so uv trusts the operating system's certificates; see
[TLS certificates behind an inspection proxy](#tls-certificates-behind-an-inspection-proxy).

`--version` reports installed package metadata without loading the CLI. Use
`ug --help` (or `ucode --help`) to verify that the CLI's startup imports work;
version output alone is not an installation health check. Help does not validate
workspace authentication or agent runtime behavior.

### Migrating from ucode

Reinstall under the new distribution name:

```bash
uv tool uninstall ucode
uv tool install unity-gateway
ug --version
ucode --version
ug --help
ucode --help
```

Future upgrades can use `ug upgrade` or `uv tool upgrade unity-gateway`.

### Uninstall

For a full uninstall (running `ug revert`, removing `ug`-owned directories and managed files, and
uninstalling `ug`) on macOS or Windows—for both local and MDM deployments—see
[scripts/uninstall/README.md](scripts/uninstall/README.md).

## Launch Agents

Run the tool you want:

```bash
ug codex
ug claude
ug gemini
ug opencode
ug kilo
ug copilot
ug pi
ug antigravity   # Google Antigravity CLI; `ug agy` is an alias
ug cursor   # Cursor Agent, MCP-only
ug genie    # Genie Code CLI
```

On first launch of a model-backed agent, `ug` prompts for a Databricks
workspace, authenticates, and writes local agent config. Later launches reuse
the saved workspace and credentials.

`ug genie` starts [Genie Code CLI](https://docs.databricks.com/aws/en/genie-code/genie-code-cli)
and forwards its arguments, for example `ug genie resume --last`. If Genie is missing,
UG offers its official installer. Run `ug configure --agents genie --profile <oauth-profile>`
to register workspace MCP servers. UG also makes its
downloaded home skills available in Genie's skills directory, preserving existing
same-name skills. Project skills use `.agents/skills`. Genie uses its own
Databricks-provided models and Genie billing. UG's model selection, smart routing and
managed agent model settings do not configure Genie. Genie independently selects its model
workspace and requires OAuth user login. UG cannot set or verify that workspace. Its MCP
servers use UG's selected workspace, so check both selections when switching workspaces.
`ug --workspace … genie` is unsupported. `--global` skips Genie because its configuration
is user-scoped. Use `ug genie -- --help` for its options.

UG excludes `system.ai.genie_one_mcp` from Genie's managed MCP registrations to avoid
duplicating Genie's native Genie One integration. Other agents still receive that service.
Genie Code CLI v0.5.1 predates the native integration, so this setup does not provide
Genie One to that version; use a Genie release with native Genie One support when available.

When Claude Code or Codex is older than the minimum version `ug` supports, `ug`
asks before upgrading it in place. Set `UG_AUTO_UPGRADE_AGENT=1` to upgrade
without asking, for example from a launcher that manages the agent install.

Codex smart routing now requires 0.171.0, including existing managed-enabled
workspaces. See the [compatibility and upgrade note](#codex-smart-routing-compatibility)
for upgrade offers and automatic fallback when managed routing is unavailable.

OpenCode and Kilo offer the Claude, Gemini, open-weight (Kimi, GLM, DeepSeek) and GPT
models that `ug configure` discovers, except gpt-oss. When the workspace's managed config lists
models (`sources` or `model_services`, including `catalog.schema.*` wildcards), they offer exactly
that list, and `default_model` is the starting model. The legacy `models` key is the fallback for
OpenCode and Kilo when neither static key is set, and also writes their machine-wide allow-list.
Gemini CLI and Pi still read only the legacy `models` key, so they ignore a static list. A list
that names only models OpenCode or Kilo can't serve (for example gpt-oss) leaves Kilo and OpenCode
v1 with no Databricks models when ug installs that allow-list, and the launch says so (OpenCode v2
ignores `provider.*.whitelist`). Under `--user` or `UG_SKIP_OS_SETTINGS` ug installs no allow-list,
so the developer's own models remain available.

Use `ug opencode --model system.ai.glm-5-3` (or `-m`) to select a configured
model for one launch. OpenCode's `provider/model` form is also accepted.
Unknown Databricks models produce an error; this option does not add models
to discovery or change ug's saved default. `ug kilo --model` works the same way.

Pi offers GPT (including gpt-oss), Gemini, Kimi, GLM and DeepSeek models, the newest Claude model of
each family, and older Claude models from 4.5 on. With `--skip-preflight`, the older Claude models
aren't listed. `ug pi --model system.ai.<name>` also accepts any other live chat model, for that
launch only. ug refuses one it won't serve before Pi starts: a model the gateway says can't call
tools or that offers no chat API, and any image-generation or embedding model by its name. A name
ug doesn't find in the workspace's model list goes to Pi, which reports it as not found if it isn't
there. Gemma 3, Llama and Qwen3 Next ask for no more output tokens than the gateway allows them,
and another chat-only model ug has no limits for asks for at most 8,192. `ug pi` stops if the
workspace has no Claude, GPT, Gemini, Kimi, GLM or DeepSeek model, even when you name another live
model.

When the managed config sets Pi's legacy `models` key, Pi offers every model in that list that it can
use, including several Claude models of one family, and no others. `--model` can't add another:
ug refuses a `system.ai` model, and Pi reports any other name as not found. If Pi can't use any model in that list, it falls back to the models ug
discovers, and `--model` works as usual.

OpenCode and Kilo list the newest Claude model of each family, then older ones from 4.1 on, plus GPT,
Gemini, GLM, Kimi, DeepSeek, Amazon Ergo, Grok and Qwen3.5 122B models. An older Claude model never
becomes the default. Qwen3.5 122B sometimes fails coding tasks, so it is the default only when nothing
else is available.

`ug antigravity` (or `ug agy`) runs Google's Antigravity CLI 1.6.2 or later in its
Enterprise Gateway mode, so it never asks for Google sign-in. It offers the workspace's
Gemini models under the names Antigravity knows them by (`system.ai.gemini-3-8-flash` is
`gemini-3.8-flash`) and explicitly selects the newest for each launch, including headless
sessions. A local proxy refreshes the Databricks token
for the whole session and maps each name back to its Databricks model. `--model` accepts
either name, or one of Antigravity's thinking tiers such as `gemini-3.8-flash-high`.
Antigravity drops a request and retries it when no response headers arrive within 60 seconds,
which long-thinking turns can exceed. If the gateway has not answered after 30 seconds, the
proxy replies `200 text/event-stream` itself, sends an SSE keepalive comment every 15 seconds,
and reports a later gateway error as an in-stream `error` event. Set
`UG_ANTIGRAVITY_EARLY_HEADERS_AFTER_S` to change the 30 seconds, or to `0` to turn this off.
`--provider` routes through a Gemini Enterprise Model Provider Service, as with
`ug gemini`; choosing External Models in `ug configure` saves one. When the service declares
several models, configure starts on the newest; when it serves any model without declaring
one, configure asks which to start on. `--model` picks another at launch.

`ug antigravity --model system.ai.claude-opus-5-5` starts a session on a model that isn't Gemini.
It works for the workspace's Claude, GPT (up to 5.5), and other models served through Chat
Completions. These models aren't available with `--provider`, which offers only the service's Gemini
models. A session uses one protocol, so `/model` switches between these models or between Gemini
models, not from one group to the other, and `agy acp` (JetBrains and Zed) works with Gemini models
only. GPT 5.6 and later, Gemma 3, Llama 4, and Llama 3.1 are refused with the reason, because their
tool calls fail there.

`ug` installs the CLI with Google's installer when it
is missing (macOS and Linux). On a workspace with a managed config, which can't enable
Antigravity yet, run `ug agents add antigravity` to use it self-managed.

`ug copilot` lists every Claude and GPT model you can use on the workspace in
Copilot's `/model` picker, by readable names such as "Claude Opus 5.5", and you can
switch between them mid-session. Claude
models use the Anthropic Messages API, GPT-5 and newer use Responses, and older
GPT models use Chat Completions. GLM, Kimi and DeepSeek models are listed too, and so is any other
model the workspace lists with Chat Completions and tool calling, such as Grok, Llama 3.3,
Qwen and Amazon Ergo. Gemini models come last, on the Anthropic Messages API, when the workspace
lists them with it; the GitHub Copilot app doesn't get them. Other Gemini models, `gpt-oss`, Gemma 3 12B and Llama 4 Maverick models aren't
offered; `--model-location` (below) can reach some of them.
`ug copilot --model claude-opus-5-5` (or `system.ai.claude-opus-5-5`, or Copilot's
own `databricks/claude-opus-5-5`) picks the model a session starts on;
an unknown or unsupported model fails before Copilot starts and lists the
available ones. ug passes Copilot a per-session model registry, so your own
`~/.copilot/providers.json` and `COPILOT_PROVIDER_*` settings apply only to plain
`copilot`. Use plain `/model`, not `/model --global`, inside `ug copilot`: a
global choice is saved for plain `copilot` too, where the Databricks models don't
exist. Requires Copilot CLI 1.0.106 or newer.

`ug copilot` runs Copilot against a loopback proxy for the session. Copilot holds only
a random session secret, kept in the session's `~/.copilot/ug-providers-<id>.json`
registry (readable only by you, deleted when the session ends); the proxy adds a fresh Databricks token to
each gateway request, so OAuth sessions keep working past token expiry without a
restart, and no Databricks token is written to disk. If the Databricks sign-in itself expires,
Copilot shows a "Databricks sign-in expired" error; run `databricks auth login` and
restart `ug copilot`. Proxy errors are logged to `~/.ucode/logs/copilot-proxy.log`.

So that AI Gateway's usage table can tell sessions and subagents apart, the proxy sends each request
a `session-id` header: the UUID of the session you resume with `--session-id` or `--resume`, or for
a new session a new one that ug passes to Copilot as `--session-id`. A session picked another way
(by name, `--continue`) gets an id of that launch only. A subagent's requests also get a
`thread-id` of that session and the subagent. Copilot Chat in VS Code sends its chat's id as
`session-id`.

`ug copilot --provider <catalog>.<schema>.<name>` routes the session through a Model Provider
Service instead, and `/model` lists that service's models: Claude models of an Anthropic service,
and the chat models of an OpenAI, Azure OpenAI, Microsoft Foundry or Bedrock service. Copilot reaches
a Gemini Enterprise service's Gemini API models on Chat Completions, which the gateway translates
to the Gemini API. For a service that
allows every model, `/model` lists the models the gateway reports for it, which the provider
account may not serve; name the one to start on with `--model`. Services that relay a Claude subscription work only with Claude Code. Interactive
`ug configure` offers the matching services under **External Models**, and a managed workspace
config can set one for Copilot. `ug copilot --model-location <catalog>.<schema>` uses the model
services of one schema instead: services named like Claude or GPT models use their usual API, and
the rest go through the gateway's Anthropic endpoint, as for Claude Code. Copilot sends images only to
the services whose Unity Catalog listing says they take image input.

`ug opencode --provider <catalog>.<schema>.<name>`, `ug kilo --provider ...` and
`ug pi --provider ...` offer only the chat models of an Anthropic, Amazon Bedrock, Bedrock Mantle,
OpenAI, Azure OpenAI, Microsoft Foundry or Gemini Enterprise service. Claude models use Anthropic
Messages, GPT models OpenAI Responses, a Gemini Enterprise service's models the Gemini API, and
other models, such as DeepSeek or Kimi, Chat Completions. `--model` takes the
service's own model id, such as `deepseek.v3.2`. For an Amazon Bedrock or Bedrock Mantle service
that allows every model, they list both its Claude models and its other models. A service that allows
every model may serve one it doesn't list; name it with `--model`. Pi has a `--provider` option of its own: ug takes a value
shaped like `<catalog>.<schema>.<name>` and passes any other value, such as `databricks-openai`, to
Pi. To give Pi a value with that shape, put it after `--`: `ug pi -- --provider <name>`.

`ug claude --provider <catalog>.<schema>.<name>` and `ug codex --provider ...` also
accept custom Model Provider Services. The upstream endpoint must natively support
Anthropic Messages for Claude or OpenAI Responses for Codex; MPS calls to a custom service do
not translate between APIs. Declare those APIs on the service's targets. Custom deployment names
are preserved and can be selected with `--model`.

For every supported provider, Codex accepts only targets declared with OpenAI Responses
(`openai/v1/responses`). Restricted services with no compatible targets are hidden from
the provider picker and rejected when selected explicitly.

`ug codex --provider <catalog>.<schema>.<name>` on an Amazon Bedrock (runtime) service turns off Codex's
built-in `web_search` for that launch, because Bedrock's Responses API rejects it, and registers the
`system.ai.web_search` MCP service instead. Nothing is added if that service is already configured
for Codex. Bedrock Mantle and other providers keep the built-in tool.

Without a managed workspace config, `ug claude` automatically discovers gateway
models for Claude Code's `/model` picker. Discovery defaults to `system.ai` when
no provider or model location is selected. Use `--provider` or `--model-location`
to select another model source; managed workspace configs control their own sources.
`ug claude --provider <catalog>.<schema>.<name>` also supports Claude deployments on
Microsoft Foundry. Claude uses only targets declared with Anthropic Messages
(`anthropic/v1/messages`), except on OpenAI and Azure OpenAI services: there the gateway translates
Claude Code's Messages requests to OpenAI Responses or Chat Completions for the models its model
catalog approves, and Claude uses the service's targets that the gateway lists for it. An allow-all
service uses every listed model when the listing serves none of its targets. `ug claude --provider`
refuses such a service when the gateway lists none of its models, even with `--model`.
`ug configure` hides it in that case. When the listing fails, is malformed, or takes over
5 seconds, both warn: launch continues with the declared targets, unpinned when there are none,
and `ug configure` offers the service anyway. Restricted services with no compatible targets are
rejected. Deployment names are passed unchanged. When no target identifies a Claude family, the first compatible target becomes the
default.
Use `--model <deployment>` to select another deployment or a model on an allow-all service
without declared targets.
Interactive `ug configure` also offers a **Custom Model Location** (`<catalog>.<schema>`) for
Claude Code, Codex and Copilot alongside Databricks Hosted and External Models. The choice is saved
with the rest of the configuration, so later `ug claude` / `ug codex` / `ug copilot` launches use it; an
explicit `--provider` or `--model-location` still overrides it for that launch.

`ug codex` validates discovered models with the installed Codex binary and publishes
them to `~/.ucode/codex-model-catalog.json`, referenced by shared `~/.codex/config.toml`
for Codex App. Managed static lists use the same path during `ug configure`. The
latest refresh supplies the app's catalog; custom catalogs (including Isaac's) and
custom providers are preserved. The app's gateway provider and authentication must
already be configured. Validation covers the local Codex binary.

For custom model services in a managed static list, UG reads the downstream model IDs
from the service's routing configuration and uses their native Codex metadata. The full
service name remains the request model. This covers external and pay-per-token
destinations, including primary routes and fallbacks. Mixed-model services use shared
reasoning levels and input types, the smallest context limits, and common optional features
with ordinary tools. Incompatible reasoning levels or input types produce an actionable error.
UG warns and keeps generic defaults if destinations are unreadable or do not expose a model ID
(including provisioned endpoints).
Lookups share a five-second budget. Offline `--from-file` previews keep generic metadata
without signing in; authentication failures also warn and retain generic metadata.

`UG_SKIP_CODEX_CATALOG_BUILD=1` stops ug from rebuilding a managed static list's catalog.
The build's model-service lookups and `codex debug models` subprocesses are skipped; relay
checks still run. The variable is ignored for a Model Provider Service or a saved model
location. Under `ug configure --global`, the machine-wide catalog an earlier run built and
the system `config.toml` reference to it stay as they are; with no earlier catalog, the
system `config.toml` names none.

When the skip applies, ug stops naming its own catalog in its profile layer, so Codex uses
the `model_catalog_json` from `~/.codex/config.toml` or the machine-wide config. After a
workspace switch or a change to the managed list, a catalog ug built earlier keeps listing
the old models until a run without the variable rebuilds it. When no catalog is configured
anywhere, smart-routed launches also skip the session routing catalog, so plaintext task
routing is off and subagent assignments stay encrypted.

Codex loads the catalog at app-server startup. When ug reports a catalog change,
finish active tasks, restart the app server on the **connected host**, then reconnect.
Use `codex app-server daemon restart` for a standalone managed daemon; otherwise
restart the process or application that owns the server. Reconnecting or reopening
the desktop app can reuse a remote server with the old list.

ug removes its shared reference on discovery/validation failure, reconfiguration,
revert, or before installing/updating Codex. After an update, run `ug codex` to refresh
discovery or `ug configure` for a managed static list, then restart the app server.

## Configure

```bash
ug configure
ug configure --agents claude,codex
ug configure --workspace https://first.databricks.com
ug configure --profile DEFAULT --agents claude,codex
ug configure --user
ug configure --agent claude --model-location main.models
ug configure --agents claude,codex --provider main.default.anthropic
ug configure --agents claude,codex --global --mdm --skip-installs
```

With both flags, `--workspace` is the target UG saves and uses; `--profile` selects authentication.
An existing profile must belong to the same host. Login preserves the profile's saved workspace;
`--use-pat` also rejects a profile that specifies a different workspace ID.

When a workspace publishes a coding agent config, `--agents` configures only the listed agents the
admin enabled and warns about any that are not enabled; if none remain, it reconciles shared
workspace settings and exits successfully without configuring agents. Without `--agents`, configure
applies the config to every enabled agent.

`--model-location <catalog>.<schema>` and `--provider <catalog>.<schema>.<name>` pick the model
source without the interactive picker, so a script can configure it. `--model-location` applies to
Claude Code, Codex, and Copilot (CLI, VS Code and app); `--provider` also applies to Gemini CLI,
OpenCode, Kilo and Pi. Either
needs `--agent`/`--agents`, and they cannot be combined. Cursor may share the run but takes no
source. The choice is saved for later launches, and each one replaces the other. A bad Copilot
source fails before anything is saved. A managed config that enables agents names the source itself
and rejects both flags.

By default, `ug configure` writes both the per-user settings and the machine-wide Claude Code and
Codex managed settings. On Linux and macOS it uses `sudo`, with or without a terminal: run headless
as root (or with passwordless `sudo`), since a write that can't be authorized fails the command. On
Windows it writes directly and requires an elevated (Run as administrator) process.
`ug configure` (without `--global`) also applies published agent native settings pass-through
(`agent_native_config`). When Claude Code sets `agent_native_config.claude_code.managed_settings`,
it takes over completely and ignores legacy `agent_native_settings`. On Linux and macOS, Codex
writes native defaults to `/etc/codex/config.toml` and native requirements to
`/etc/codex/requirements.toml` using the same ownership rules as `--global` (omitting the provider
lock for relayed and tracing setups). On Windows, Codex writes native requirements to
`C:\ProgramData\OpenAI\Codex\requirements.toml` and merges native defaults into
`~/.codex/config.toml` without overwriting keys the user already configured. Kilo Code merges
`agent_native_config.kilo.managed_config` into its machine-wide managed config
(`/etc/kilo/kilo.json`, `/Library/Application Support/kilo/kilo.json` on macOS, or
`C:\ProgramData\kilo\kilo.json` on Windows), and OpenCode merges
`agent_native_config.opencode.managed_config` into its machine-wide managed config
(`/etc/opencode/opencode.json`, `/Library/Application Support/opencode/opencode.json` on macOS, or
`C:\ProgramData\opencode\opencode.json` on Windows), which each agent applies over user and project
config. ug keeps its own providers and model out of those files. When the managed config lists
models, ug also writes each `provider.databricks-*` entry's `whitelist` there (the listed models
for that provider, or an empty list when none is listed; when the list names only models the agent
can't serve, every provider gets an empty list), so developers can't use other Databricks models
through ug's Databricks providers (note: OpenCode v2 ignores `provider.*.whitelist`, while OpenCode
v1 and Kilo enforce it). Under a `model_provider_service`, a list that names the service's models
gives exactly those ids to `databricks-anthropic`, `databricks-openai` and `databricks-oss`, the
providers a provider launch uses, and `databricks-google` and `databricks-grok` get empty lists.
When the list allows the whole service (`<service>.*`), those three providers get no `whitelist`,
since a list of ids can't name models the service adds later: the gateway's permissions decide
which of the service's models a developer can call. ug removes these keys once the workspace stops enabling the agent or drops
the list. `ug configure --global` writes those files too. Reconfigure refreshes
these settings, preserves unrelated settings, and drops values the admin removed; `ug revert`
removes them. Machines already provisioned with `--global` continue to use their installed policy;
an administrator updates those machines with `--global`.
`--global` writes only the machine-wide managed settings and leaves every per-user setting alone:
`~/.claude/ucode-settings.json`, `~/.codex/ucode.config.toml` and `~/.codex/config.toml`, user MCP
servers, skills, Databricks AI Tools, and Desktop/Cowork user settings. Claude Code has
machine-wide CLI settings, and Codex has them from 0.134.0 on; macOS and Windows also support
Desktop MDM provisioning. Kilo Code and OpenCode get the admin keys and the model allow-list in
their machine-wide `kilo.json` and `opencode.json`.
Other CLI agents are skipped with a note, so a run that names only them does nothing. It fails for `--mcp`, `--enable-databricks-ai-tools`, a subscription
relay, and `UG_SKIP_OS_SETTINGS`. It also fails when `ug` or its Python is in a user's home folder
(checked through symlinks), since every user's agents run them: install ug in a shared location
first, as `scripts/mdm/macos-provision.sh` does with `UV_TOOL_DIR`, `UV_TOOL_BIN_DIR`, and
`UV_PYTHON_INSTALL_DIR`. Workspace MCP servers that only user settings can hold and a static Codex
model list without a managed catalog are skipped with a warning (the `web_search` MCP server is
skipped with a note). ug still saves its own state in `~/.ucode` and your Databricks login. Only that run is limited: each
user's first launch writes their per-user settings as usual.
`--user` skips OS-managed files, like `UG_SKIP_OS_SETTINGS`, and needs no sudo or administrator
rights; use it when you launch through `ug`. Unless an installed published-config marker is already
present on the machine, `--user` fails while a managed file for the agent exists (since managed
settings take precedence; for Kilo Code and OpenCode, only a managed file that sets `model` or a
`databricks-*` provider beyond ug's `whitelist` counts). When the workspace publishes a managed config, a `--user` run that
registers its MCP servers and skills also fails while a managed file exists for any agent that
config enables, even if `--agents` names only others.
On such a workspace `--user` applies that config best effort to your user settings — the
enabled agents' model choices, MCP servers and skills. Machine-wide-only keys, such as admin native settings, are skipped with a
warning; an administrator installs them with `ug configure --global`. Later launches use whatever
files are present. `UG_SKIP_OS_SETTINGS=1` neither writes nor checks the OS-managed files: ug trusts
whatever is there and the agents apply their native precedence.
The choice is saved for launches after a successful configure; `ug configure` without `--user`
and `ug revert` return to the default, which writes both.
`--skip-installs` never installs, updates, or downgrades a coding agent: configure writes every
settings file it can (including the machine-wide ones) and warns, per agent, about anything it
couldn't set up because the agent's CLI isn't installed — for example Codex's static model list,
which needs the installed CLI, or Claude's plugins. Use it when provisioning installs the agents
itself, so the settings are in place before they arrive; the first `ug configure` run after an
agent is installed finishes those steps. An installed agent is never modified, and configure
warns when its version is outside the supported range; without the flag `ug configure` installs a
missing agent as before.

`ug configure --preserve-sessions` skips writing files (and in-place binary upgrades/downgrades)
that break or disrupt running agent sessions, warning only when pending changes were not written
and exiting `0`:

- **Codex**: `/etc/codex/requirements.toml` (Windows:
  `%ProgramData%\OpenAI\Codex\requirements.toml`), `/etc/codex/managed_config.toml` (Linux/macOS),
  and in-place Codex binary upgrades/downgrades.
- **Claude Code**: `managed-settings.json` (`/etc/claude-code/`,
  `/Library/Application Support/ClaudeCode/`, `%ProgramFiles%\ClaudeCode\`), `ucode-plugins/` (the
  managed mod files beside `managed-settings.json`), `~/.claude/settings.json`, `~/.claude.json`,
  `~/.claude/skills/`, and in-place Claude binary upgrades/downgrades.

For Claude Desktop, default `ug configure` and `--user` both write only the user's
3P JSON profile, generated marketplace, and native Cowork registration/cache. They leave
root files untouched. Explicit `--global` skips those user-level Desktop writers; machine
policy and plugin provisioning use the macOS and Windows MDM paths. CLI-agent scope handling is
unchanged. If Desktop has not initialized a Cowork account directory, ordinary configure
skips plugin setup until that directory exists. See
[Desktop plugin installation](docs/claude-desktop.md#cowork-workspace-skills-and-mcp-servers).

For macOS and Windows MDM deployment, run `ug configure --agents claude --global --workspace <url>`
with a preinstalled shared runtime (on macOS, machine writes request `sudo` when needed; on
Windows, run from an elevated terminal or SYSTEM deployment script). On macOS this publishes
Desktop's managed plist with connectors/tool search and an organization plugin containing
skills/hooks; on Windows it publishes policy under `HKLM\SOFTWARE\Policies\Claude` and an
organization plugin under `%ProgramFiles%\Claude\org-plugins\ug` (workspace-skill delivery on
Windows is deferred). Desktop loads the plugin directly; no LaunchAgent or per-user marketplace
refresh is installed. It leaves Desktop's user profile and marketplace source unchanged. Linux
skips Desktop under `--global`.
Desktop provisioning failures warn without failing CLI setup. Ordinary `ug revert` attempts
user and MDM cleanup, requesting `sudo` on macOS or requiring an elevated process on Windows for
machine files when needed.
Provisioning credentials stay separate from users' Desktop authentication.
See [MDM prerequisites, deployment, and validation](docs/claude-desktop-mdm.md).

### Hosts that serve several workspaces

An account custom URL (such as `https://acme.cloud.databricks.com`) serves every workspace of the
account. Select the workspace the way the Databricks CLI does:

```bash
ug configure --workspace 'https://acme.cloud.databricks.com/?w=1234567890123456'
ug configure --profile acme   # a profile whose host is the custom URL and that has a workspace_id
ug claude --workspace 'https://acme.cloud.databricks.com/?w=1234567890123456'
```

`?o=` and `?workspace_id=` work too. ug keeps the custom URL as the workspace URL, gets the account
token from the profile, and sends the workspace id as `X-Databricks-Org-Id` and
`X-Databricks-Workspace-Id` on every request to that host: its own requests, its proxies, and the
headers it writes for each agent. On a host that serves one workspace the id is ignored. With no
profile for the host yet, the first login names one `ug-<name>`.

Not supported yet on these hosts: disaster-recovery stable connection ids, signing in to an MCP
service connection that needs your own login, and the MDM bootstrap script. MCP servers are
registered through `ug mcp-proxy`, never as the agent's own OAuth connection.

### Server-side web search for Claude Code

ug denies Claude Code's native `WebSearch` and registers its own `web_search` MCP. For one launch,
`UG_CLAUDE_SERVER_SIDE_WEB_SEARCH=1 ug claude` instead uses the Unity Gateway's server-side search,
writing no file. If the OS-managed settings, their `managed-settings.d`
drop-ins, or the user settings deny `WebSearch`, ug warns and keeps its MCP for that launch.
To make it the default, run `ug configure --enable-server-side-web-search` (`--disable-...` undoes it;
omitting the flag keeps the saved choice). An explicit `ug configure` then also removes a bare
`WebSearch` deny from the OS-managed settings unless your admin settings request it, and `ug revert`
restores it only if that deny list wasn't edited since. ug never writes the deny to the managed file.
Relayed launches are unaffected.

### Default-model reporting for Claude Code

A `ug claude` launch sends `default_model` to the gateway, routed or not. It requires the managed
recipe mod, which bare or `--global` `ug configure` (or a managed run) installs; `--user` and
`UG_SKIP_OS_SETTINGS=1` runs install no machine-wide files. The field is the session's configured
default model — the workspace's managed default, else what Claude's own settings files set — absent
when none resolves, and a `--model` never feeds it. Relayed launches send it too. The resolution
rules live in [docs/claude-mod.md](docs/claude-mod.md).

### TLS certificates behind an inspection proxy

`ug`'s own HTTPS requests verify servers against the operating system's trust store (Keychain on
macOS, the certificate store on Windows, the system CA bundle on Linux). That is where an
enterprise TLS-inspection proxy's root certificate is installed, so `ug` trusts what curl and your
browser trust. To use Python's own certificate chain instead:

```bash
ug configure --tls-trust-store python   # saved as tls_trust_store in ~/.ucode/state.json
UG_TLS_TRUST_STORE=python ug claude     # one command; overrides the saved choice
```

| Value | Certificates trusted |
|-------|----------------------|
| `os` (default) | The operating system's trust store |
| `python` | Python's own chain. `SSL_CERT_FILE` / `SSL_CERT_DIR` add a CA bundle for most requests; the Databricks SDK and metrics upload use `requests`, which reads `REQUESTS_CA_BUNDLE` instead, so set both |

`UG_TLS_TRUST_STORE` wins over the saved `tls_trust_store`, which wins over the default; an unknown
value warns and is ignored. `--tls-trust-store os` switches back, and `ug revert` clears the saved
choice. The setting covers every request `ug` and its helpers (`ug mcp-proxy`, tracing, usage
reporting) make. A certificate verification error names the trust store in use and how to
change it. On macOS and Windows the OS store also applies the platform's own TLS rules, so it can
refuse a certificate that Python's chain accepts (macOS, for example, requires a server
certificate to list the server-authentication usage); `python` is the way out.

With `os` in effect, `ug upgrade` also has uv read the OS trust store (`UV_SYSTEM_CERTS=1`, and
`UV_NATIVE_TLS=1` for older uv). The first install runs before `ug` exists, so behind an inspection
proxy pass it yourself: `uv tool install --system-certs unity-gateway`
(`--native-tls` on older uv).

Agents and the Databricks CLI are separate programs with their own trust settings. An agent built
on Node.js that uses Node's bundled roots reads the OS store with `NODE_USE_SYSTEM_CA=1`, or one
extra bundle with `NODE_EXTRA_CA_CERTS`.

### Extra headers for one session

```bash
ug --header "x-databricks-traffic-id: testenv://liteswap/<pod>" claude
UG_HEADERS="X-Team: eng" ug codex
```

`--header` (repeatable) and `UG_HEADERS` (one `Name: value` per line) add headers to that launch's
Databricks requests only: Claude Code's, Codex's, OpenCode's, Kilo's, Pi's, GitHub Copilot CLI's
and Antigravity CLI's gateway requests, and ug's own requests (workspace APIs, MCP proxy, web
search, smart routing). A header already sent keeps its value. No config file changes: at most,
Claude Code reads them from a launch settings file only you can read. When Claude exits, ug
deletes it, or rewrites it without them when the launch's directory (`~/.ucode/claude-v2-*`) stays
for a session the agent view may respawn. A ug that is killed, or whose console is closed on
Windows, can't do either, and the file keeps them, in a temporary directory or in that launch
directory, which a later launch removes once no agent-view session names it.

`UG_HEADERS` is inherited by every child process, including an agent started from another agent's
session, so an agent launch drops an inherited `Databricks-Custom-Coding-Agent` and the gateway
attributes the session from ug's `User-Agent`. To name the coding agent yourself, pass
`--header "Databricks-Custom-Coding-Agent: <name>"` on that launch.

- **Claude Code**:
  - With ug's current header mod enabled, the mod adds them. Only `ug configure` installs or
    upgrades it beside the managed settings (with sudo, or as an administrator on Windows; not under
    `--user` or `UG_SKIP_OS_SETTINGS`); a launch never writes there. Without a terminal, configure
    needs passwordless sudo and an existing managed file.
  - Otherwise, ug adds them to `ANTHROPIC_CUSTOM_HEADERS` in the launch's `--settings`, a private
    file that ug deletes or rewrites without them when Claude exits, as above, so header values
    stay off the command line, and off the disk once ug exits. A header
    already in that variable in the settings ug composes for the launch keeps its value over a
    `--header` of the same name. A caller's `--settings` can't do that: ug's settings replace its
    value for that variable.
  - Managed settings that set `ANTHROPIC_CUSTOM_HEADERS` outrank `--settings`, so there only a mod
    adds them. Another tool's copy of the mod, such as Isaac's, also adds them, and the launch
    doesn't warn. With no mod enabled, or an out-of-date one of ug's, the launch warns and Claude
    doesn't send them.
  - A machine whose settings come from your workspace's published agent configuration doesn't take
    per-launch headers, which `ug configure` can't change; the launch warns.
  - ug doesn't pass `Authorization`, `x-api-key`, `Content-Type`, or ug's Model Provider Service,
    parent-schema and workspace-selection headers from a launch, and the launch names any it drops.
    A current mod skips them too, but an out-of-date or another tool's mod may send them;
    `ug configure` updates ug's.
- **Codex**: added to the launch's `-c` provider headers.
- **OpenCode**: added to each ug provider's headers through the launch's `OPENCODE_CONFIG_CONTENT`,
  merged with any inline config you already set there, whose headers win. When ug can't read that
  config, the launch warns and OpenCode doesn't send them.
- **Kilo**: the same, through the launch's `KILO_CONFIG_CONTENT`.
- **Pi** (0.80.4 or later): added by an extension ug loads for that launch only, to each request
  to a ug provider, so other Pi sessions don't send them. With an older Pi, or one whose version ug
  can't read, ug warns and doesn't send them.
- **GitHub Copilot CLI**: added by the session's local proxy to every gateway request. A session
  signed in to GitHub through ug's seat relay sends the headers `ug configure --agents copilot`
  last saw instead.
- **Antigravity CLI**: added by ug's local gateway proxy, so they never reach Antigravity's
  environment. A header Antigravity's request or the proxy already sends, including the
  credential, keeps its value.

Available coding agents are `codex`, `claude`, `gemini`, `opencode`,
`kilo`, `copilot`, `pi`, and `antigravity`. `cursor` can be included in `--agents` for MCP-only setup;
Cursor models still run through your Cursor account. `vscode` can be included in `--agents` to
install ug's extension for Copilot Chat in VS Code; it is configure-only, with no `ug vscode`
launch command.

`UG_WORKSPACE` can provide the default workspace. An explicit `--workspace` or
`--profile` takes precedence.

On macOS, Windows, and Linux, successful Claude Code configuration also creates and
selects a dedicated Claude Desktop gateway profile. Its model list includes only
Claude-named IDs; Claude Code's catalog is unchanged. Desktop setup errors warn
without failing Claude Code configuration. See [Claude Desktop setup](docs/claude-desktop.md)
for authentication, profile preservation, and native validation limits.
When managed Claude tracing is enabled, the same profile configures Desktop's native
OTLP trace export with a refreshing headers helper; no background service is needed.
Anthropic subscription relay profiles use one helper to supply the short-lived Claude
subscription token and Databricks gateway token on macOS, Windows, and Linux.

## MCP Servers

Use `ug mcp add` to register Databricks MCP servers for coding agents. Cursor
Agent supports MCP only and requires `cursor-agent` on PATH.

Run `ug mcp add` without options to browse services by name, UC location,
and status. ✓ means configured (or managed by the workspace); ✗ means not configured.
Configured and managed services stay visible as read-only rows. `[ ]`/`[x]` indicate
what you select for this operation; `[-]` marks a read-only row.

Highlight a service to see its description, creator, and creation/update dates. Type
to filter names or UC locations, use Space to select, and Enter to save. Page Up/Down
scrolls the detail pane. Narrow terminals shorten cells and show status symbols;
the detail pane retains the full location and status.

Use `ug mcp add` to add servers without removing existing registrations:

```bash
ug mcp add --location system.ai
ug mcp add --names system.ai.slack,system.ai.github
ug mcp add --agents claude,codex --location system.ai
ug mcp add --agents cursor --names system.ai.github --workspace https://first.databricks.com
ug mcp add --agents codex --names system.ai.github --profile DEFAULT
```

`--agents` adds MCP servers without changing an agent's models. Claude Code and
Codex work even if their CLI is not on PATH: UG writes their user MCP config
directly. If that file already exists, UG detects the client without its CLI.
This works on macOS, Windows, and Linux; other agents need their CLI on PATH.
Without a CLI, status shows the saved config but cannot check the connection.

`--workspace` or `--profile` selects the workspace on a fresh setup. To switch
an existing setup, run `ug configure --workspace <url>` first. The switch uses
that workspace's saved MCP servers; switching back restores the previous ones.

Remove configured servers:

```bash
ug mcp remove
ug mcp remove --agents codex
```

List configured servers and their connection status:

```bash
ug mcp list
ug mcp list --agents claude,codex
```

Connection-backed Unity Gateway MCP services use native HTTP OAuth in Claude Code,
Codex, and Cursor when the workspace publishes a compatible client. Claude Code
uses its URL-based client ID metadata document; if it is unavailable, `ug` uses
the local `ug mcp-proxy` stdio server with the Databricks CLI's OAuth client.
Other servers and agents also use that proxy. When a proxied connection needs
provider authentication, UG opens the workspace's MCP service sign-in page and
waits up to five minutes for the selected CLI profile's user credential, then retries
the original request. Use the same Databricks account in the browser and CLI profile.
If no browser opens, use the URL in the MCP server log; click Login if the provider
popup is blocked. This flow requires the workspace's MCP service login page and user-credential API;
it does not require CLI `auth login --resource` or a CLI upgrade.
V2 Unity Gateway servers can be added with typed selectors such as
`vector-search:main.docs`, `uc-functions:main.tools`, `external:<name>`,
`genie-space:<space-id>`, or `app:<name>`.

UG automatically shares the MCP proxy across agents to reduce memory usage while
keeping each connection's session and credentials separate. No configuration changes
are needed. If a proxy connection closes unexpectedly, reconnect the MCP server in
your agent.

Claude-only setup also discovers GPT models for its generated `web_search`
server; installing or configuring Codex is not required. Search registration
requires an available Responses-capable model. Automatic selection prefers
`system.ai.gpt-6-luna`, then `system.ai.gpt-5-mini`, then the first discovered
model. UG saves this automatic choice in `web_search_model`; it is not a persistent
user override. `ug configure`, full-discovery launches, and provider-mode cache misses
replace it when discovery selects a model. If discovery selects no model, UG keeps
the saved value. Eligible warm launches reuse it through the seven-day gateway cache.

Migration: older versions documented `web_search_model` as an override. If you
set it by hand, the next `ug configure` or full-discovery launch that selects a
model replaces it with UG's automatic choice. Empty or failed discovery that
selects no replacement keeps the saved value.

Claude's generated `web_search` server uses the same saved custom OAuth CLI
profile as its harness, when configured. It stores the profile name, not an
access token, and refreshes credentials for search requests. This does not
change search permissions.

The built-in search server runs up to four searches concurrently. A slow search
does not block tool discovery or another search's result. Additional searches
wait for a worker. Cancelling a queued search prevents it from running; an
active search retains its worker until its blocking request finishes, and its
response is discarded. Closing the input stream drains accepted searches, so
shutdown can wait for the existing authentication and HTTP timeouts. Input
failure or interruption cancels queued searches and waits for active requests
to finish. This removes local serialization without changing the backend model
or speeding up an individual backend request.

Launchers that supply their own search server can first query
`ug mcp web-search --capabilities`. Contract version 1 supports setting
`UCODE_CLAUDE_WEB_SEARCH_PROVIDER=external-if-safe` on the ug child process only
when the capability response advertises that `automatic_provider` value.
The default (unset or `ucode`) retains standalone ug search. External mode
does not create, update, or delete saved search registrations. Generated
helpers carry `--managed-by-ucode`. Only the launch override created after
ownership verification exposes no tools; copied helpers and custom registrations
retain their tools even when they inherit external provider selection.

For an existing generated `web_search` entry, ug verifies its saved ownership
fingerprint and uses a launch-only MCP override pointing at the current ug
installation. This also handles older helper executables. Disabled entries
are preserved without launch overrides, and `--strict-mcp-config` excludes saved registrations without
an override. Unknown ownership, overlapping config scopes, or command-based
MCP policies produce a warning and retain the existing provider; duplicate
providers may remain. Explicit `external` selection instead fails on a conflict.
Standalone refreshes preserve edited user entries and project/local servers.
If no search model is available, they retain ownership of the installed entry so a
later refresh or external-provider launch can still verify it.
The selection does not authorize search or remove any permission denial.
Concurrent setup still uses ug's existing whole-workspace state writes. A stale
ownership fingerprint safely preserves the server and prevents automatic handoff;
this contract does not make shared setup transactional.

## Skills

Unity Catalog Skills can be registered as MCP tools or downloaded into local
agent skill directories. Run `ug skills add` without selectors to browse individual
skills in the same table and metadata pane as the MCP browser, plus the bundle name.
✓ Installed requires a recorded download of that exact UC skill with `SKILL.md` still
present at every target agent directory (`--path`, or your home directory). A matching
bundle name from another schema or metastore does not qualify. Unattributed local
bundles and incomplete installations show ✗ Not installed, with an explanation in the
detail pane. Installed skills remain selectable for updates.
Missing metadata is shown explicitly. `Created by` is the UC creator, which may
differ from the author of the bundle.

```bash
# Set up the Databricks skills MCP so your agents can create and manage skills through ug.
ug skills

# List configured skills and how each was configured.
ug skills list

# Download every skill in a schema into your local agent skill directories.
ug skills add --location main.default

# Download specific skills by fully-qualified name (may span schemas).
ug skills add --names main.default.my-skill,ml.prod.other-skill

# Add a schema to the MCP connection scope, exposing its skills as MCP tools.
ug skills add --location main.default --via mcp

# Interactively pick downloaded skills to delete.
ug skills remove

# Delete a specific downloaded skill by fully-qualified name.
ug skills remove --names main.default.my-skill

# Drop a schema from the MCP connection scope.
ug skills remove --location main.default --via mcp
```

## Commands

| Command | Description |
|---------|-------------|
| `ug status` | Show workspace, generated files, models, and skill MCP scope |
| `ug configure` | Configure workspace, models, agent files, and optional Databricks AI tools |
| `ug configure --dry-run` | Preview config changes without writing files |
| `ug mcp add` | Add MCP servers without removing existing registrations |
| `ug mcp remove` | Unregister configured MCP servers |
| `ug mcp list` | List configured MCP servers and connection status |
| `ug agents add <agent>` | Allow a non-admin-enabled agent to run self-managed |
| `ug agents remove <agent>` | Remove an agent from your self-managed list |
| `ug agents list` | Show the admin-managed and self-managed agents |
| `ug skills` | Set up the Databricks skills MCP so agents can create and manage skills |
| `ug skills list` | List configured skills and how each was configured |
| `ug skills add` | Add skill MCP scopes or download skills |
| `ug skills remove` | Remove skill MCP scopes or downloaded skills |
| `ug export` | Print or write portable managed config JSON |
| `ug doctor` | Diagnose local setup and offer fixes |
| `ug usage` | Show Unity Gateway spend and budget |
| `ug web` | Open the Unity Gateway page for your workspace in a browser |
| `ug revert` | Clear saved state and restore backed-up config files |
| `ug upgrade` | Upgrade Unity Gateway |

`ug usage` shows up to five Unity Gateway budget limits with the highest usage
percentages, with a short budget ID on each entry. It tells you when more limits
exist. Run `ug usage --all` to show every limit. Both commands use your configured
workspace login.

A launch (`ug claude`, `ug codex`) uses the workspace's managed coding agent config that
`ug configure` last saved and does not refetch it. After an admin changes that config, run
`ug configure` to pick it up.

Databricks AI Tools are installed only by `ug configure`, never by agent launch
commands. Use `--enable-databricks-ai-tools` or `--disable-databricks-ai-tools`
with `ug configure` to control installation.

## Claude Routing Plugin

Smart routing passes generated agents through a per-launch `--plugin-dir`,
alongside `--settings`, without persistent plugin registration. One temporary
directory holds the settings, socket, and plugin and is removed when the launch
finishes or fails. Existing hook configuration and disable/revert behavior are
unchanged. Native daemon/background propagation of the plugin remains unverified.

The routing notice names the generated agent selected for launch and its model.
Claude Code's own task header can still show the agent type the parent originally
requested. That name may contain a different model; it is not the routing result.

The local `~/.ucode/<agent>-smart-routing-decisions.jsonl` logs also retain the
candidate models, their harnesses, and the router name sent with each recorded
decision. Feedback investigations can compare the selection with that original
menu without querying the router again.

Claude and Codex routing reasons summarize the task profile in plain language, such as
"This task has a clear target and limited scope." A separate sentence explains when
model availability requires a higher tier. Custom gateway notices are retained, and
older or unrecognized responses keep their original wording. Diagnostic records keep
the displayed reason in `rationale` and the gateway's explanation in `raw_rationale`.
Codex decision records cap each reason at 1,000 characters and identify the assignment
by `task_sha256` (SHA-256 of its UTF-8 text) and `task_length` (characters). The router
and native child still receive the complete assignment. Reasons can quote task content,
so these logs may still contain sensitive details. Claude's audit format is unchanged.

Smart-routed Claude and Codex sessions also write a per-session log at
`~/.ucode/smart-router/sessions/<harness>-<session_id>.jsonl` (for Codex, the root session id
that its subagents share). Each record keeps a 160-character first-line preview of the
assignment, its SHA-256 and length, the full reason, the candidate models, and the routing
time. Files are created with `0600` permissions. Logs older than 30 days are removed
when a new session log is created. Unlike the
decision records above, the reason is not capped, and it can quote task content. Claude's
`/smart-router logs` pane reads this log. In Codex, `$smart-router logs` prints a table of
the last 20 decisions and validation results, and `$smart-router logs --id <ID>` shows one.
Use a full ID or unique prefix of 4–32 lowercase hexadecimal characters from the table.
The native session tool binds both commands to the current root conversation, including
in Codex Desktop launched through UG. Reports remain available after routing is off and
return the shared reader's output unchanged in a `text` code block. The reader requires
no authentication, route selection or task inference; invoking the skill can still use
an ordinary model turn. Desktop requires the native logs capability. Codex CLI retains
the launching-interpreter fallback when native logs is unavailable; Desktop does not
guarantee those CLI environment variables.

Wherever Smart Routing names the model it picked (the routing card and launch receipt, the
first-prompt notice, the logs, and Cowork's routing label), it shows the router's canonical
model id from the `canonical_model` field of the `routes:select` selection `params`. That
id also names a custom model service or Model Provider Service by the model behind it. A
server that omits the field gets the model as it was offered to the router, with any
Anthropic gateway alias decoded and nothing else removed. Only the selected model has a
canonical id: a log detail shows it as `Selected Model`, and adds `Model Source` with the
service id it resolves from when that differs. Candidates in a log detail, and the models in
a route validation, show their service ids as offered.

### Auto in Claude Code

Auto requires an explicit Auto version for both configure and launch, including workspaces with managed smart routing enabled:

```bash
SMART_ROUTER_CONFIG_VERSION=subagent_auto_v0 ug configure --agent claude
SMART_ROUTER_CONFIG_VERSION=subagent_auto_v0 ug claude
```

Use an Auto version for both configure and launch. `subagent_auto_v0` enables Auto
for both agents; `subagent_auto_v0_claude_only` leaves Codex routing off. The version derives `ENABLE_SMART_ROUTER_AUTO_MODE`
internally; setting that flag directly does not enable Auto.
Managed smart routing and `--enable-smart-routing` select `subagent_orch_v0_router_policies_v3` when no known version is set; routed effort, the prompt route, the router policy layer and attachment context are on, the subagent model stays visible, and Auto is off.

With the Auto version and managed Claude smart routing, configure keeps
`replaceBuiltInOptions=true` on the UG-owned static catalog and serves Auto from
one row inside it, listed first after Claude's native Default row. The row uses the
default variant's alias, with its `modelOverrides` mapping and (when an admin sets
`availableModels`) aliases and targets in `availableModels`. With the Auto version but no managed routing, configure exposes
Auto through the native custom-model slot. With an explicitly selected non-Auto version,
configure keeps the ordinary replacement picker.

UG preserves pickers owned by other managers, including Isaac. Their manager must
set `modelPicker.replaceBuiltInOptions=false` to expose Auto's native custom-model slot.
When managed settings define neither `modelOverrides` nor `availableModels`, UG can
supply Auto aliases for that session. Managed mappings and allowlists retain precedence
and must already admit Auto. A foreign custom-model slot also prevents Auto.
Changing machine-wide picker settings can require sudo; launching `ug claude` does
not install or rewrite those settings.

An installed Auto row does not enable Auto on a later launch without the version.
Ordinary launches preserve machine-wide picker metadata, so an old row can remain
visible until you reconfigure without the Auto version. Each `ug configure` removes
UG Auto aliases and picker entries unless that exact version and effective smart
routing are enabled. `ug revert` also removes them, including aliases restored from
backups. Cleanup preserves unrelated settings and resolves a saved Auto selection
to a permitted real model when possible. Both commands respect their configuration
scope. An installed row does not activate the Auto mod by itself.
`--disable-smart-routing`, an explicit `--model`, a budget recommendation and resume
retain their precedence. Other versions keep their existing Smart Router controls.

The native `/model` picker includes **Auto**:
“Delivers frontier-model quality at lower cost through Smart Routing.” Selecting it
enables UG's subagent router and opens the main-model picker. `/model auto` opens
the same picker. Use the arrow keys to scroll through the full list and Enter to select.
The current model appears first, followed by the remaining models in catalog order.

With the Auto config version, fresh sessions start in Auto with the managed default
model, or the first available model if no default is configured. An explicit ordinary model
stays selected and disables routing; resume keeps native model precedence.
Claude's standard model display is retained.
A separate `Auto (model name)` hint appears only while `/model` is Auto. Choosing
a main model through `/model auto` changes the model used by the main agent,
keeping the checkmark on Auto. The chooser has no effort controls; use native `/effort`
to change effort separately.
Escape keeps the current selection. Saving updates the Auto hint without adding a chat message.
Each running session keeps its
own selected profile, even when another session saves a different preference.
Model-switch echoes and confirmations use Auto. Native `/status` and the header for non-Claude models still show the internal
alias because Claude 2.1.290 does not expose a model-name display hook.

This uses native Claude mods, not a Claude fork, prompt-based skill, or terminal
wrapper. Configure writes these fixed aliases only for UG-owned model
pickers, preserving foreign administrator pickers and custom model options. In the
default Auto mode it enables
Claude's native custom-model row (`replaceBuiltInOptions: false`); under managed
routing with the Auto config version it keeps the replacement static catalog
(`replaceBuiltInOptions: true`) and shows Auto as one row inside it instead. This also exposes
native built-in choices when no `availableModels` restriction is configured; existing
`availableModels` and `deniedModels` policies still apply. The mod points that one row at the current Auto variant within each process; it never rewrites a
shared capability profile. In the static-catalog mode native stays on the
catalog's Auto row, so `/model` keeps Auto checked whichever main model you choose; the
mod remembers the main model per workspace and starts a fresh session on it. Claude's
context window and effort settings follow the Auto row's default model in that mode.
Launch settings supply the catalog and routing baseline;
the routing mod resolves the selected variant to its real model before inference. No synthetic model ID is sent to the gateway. Selecting
an ordinary model switches off routing through UG's existing atomic session
controls. Launches do not edit managed files or install a custom status-line script.

The Auto flow applies only to opted-in interactive subagent-routing launches. First-prompt-routing presets, headless runs,
provider launches without routing support, and Isaac's feedback-gated controls
retain their existing flows. `--disable-smart-routing` launches without the Auto routing mod. The configured row
is supplied by routed UG launches; a saved alias outside that flow maps to its
configured real model without enabling routing.
The Auto flow hides the old `/smart-router` command. The Smart Router band and
footer show ON in Auto and OFF after an ordinary model selection.
Codex supports the same explicit Auto versions; its Auto picker is described below.

Fresh launches using the Auto version start in Auto with the managed default model. With an Auto version, `--model`, `--resume` and `--continue` start on the pinned or
saved model instead of Auto (Codex skips its Auto picker but keeps subagent routing on), and
launchers that always pass `--model`, such as Omnigent, do not see Auto by default. Resume uses
Claude's native model precedence without UG injecting a new Auto selection. A configured
`ANTHROPIC_MODEL` can still override the restored model, just as it does in Claude itself. Capability recognition
uses the exact Claude ID or an explicit admin `behavesAs` hint. For other Auto aliases without a native
profile, UG uses the catalog's input limit for Claude's launch-only compaction window, up to
1M tokens. When the catalog omits the limit, UG uses 200k tokens.
If the catalog reports a limit below Claude’s 100k minimum, UG leaves compaction to Claude. Explicit native
window settings take precedence.
Native profile checks cover Opus, Sonnet, Haiku, Fable and Astra; inference coverage
uses the managed Claude catalog. Native Windows/macOS execution and actual compaction
require separate validation.

On Windows, Claude smart routing uses subagent hooks only. If first-prompt routing
is enabled, ug warns and falls back to subagent routing because the first-prompt
wrapper requires a Unix terminal.
The generated shell hooks expect Git Bash; PowerShell-only setups are not covered.

`--enable-smart-routing` and a workspace config with `smart_routing.enabled` turn routing on
through `SMART_ROUTER_CONFIG_VERSION`: they keep a known version and otherwise select
`subagent_orch_v0_router_policies_v3`. That routes subagents, enables Smart Router Orchestrator,
savings estimates, routed effort, the prompt route and attachment context for Claude and Codex, and shows subagent model details in the main TUI. Auto is off. Saved Model Provider Services
work with both agents, including without a workspace-managed configuration. UG discovers the
provider's own model catalog and sends its provider header to routing and inference requests.
Routing requests offer at most 128 models; oversized catalogs prioritize current Claude family
targets or numbered GPT targets for Codex before filling the remaining positions.
Like any version, the preset overrides individually set routing env vars.
`--disable-smart-routing` turns routing off for the launch, including over a workspace config.
On orchestrated delegation turns, the price gate can decline a routed role whose model costs
at least as much as the session's root model, when both prices are known. It applies only to
models selected by Unity Gateway; an explicit `model` in a subagent spawn remains the caller's
choice.

In the Auto flow, an explicit ordinary `--model` starts with routing off. In other
smart-routing launches, an explicit `--model`, from `ug claude --model` or a launcher
such as Omnigent, keeps subagent routing when first-prompt routing is off.
With first-prompt routing on, an explicit model still skips routing.

When a model response launches a subagent, UG buffers that step and removes
premature model claims before displaying or storing them. After launch, UG renders
the parent's report directly from that request's child records: animal name,
verified model, completion state and the recorded child answer. No special parent
output format or Stop-hook retry is required. This replaces free-form parent
summaries for that delegated request. Tool calls remain available, background
completion follows the same path, and a fresh main-agent request replies normally.
Routing-enabled responses are buffered until each model step completes.

### Codex smart-routing compatibility

Smart-routed terminal launches require Codex **0.171.0 or newer**. For earlier
versions, including 0.171.0 prereleases, UG offers its usual upgrade prompt and
checks the result before enabling routing. When routing comes from the workspace's
managed default, declining or failing the upgrade warns and launches Codex without
smart routing. An update that leaves Codex below the routing minimum takes the same
fallback. Explicit routing requests remain blocked until the upgrade succeeds or
the user passes `--disable-smart-routing`.
`UG_AUTO_UPGRADE_AGENT=1` runs that upgrade without asking. The stable floor provides
native delegation and status-line provider support. Ordinary launches retain the
0.156.0 minimum; routing CI pins 0.171.0.

A routed `ug codex app-server` cannot prompt because its stdin carries the client's
protocol. On a known older Codex it warns on stderr and runs without smart routing.

An inconclusive Codex version probe is retried once with a longer timeout. If the
version is still unknown, managed routing warns and launches without routing;
explicit routing requests stop and ask you to check `codex --version`. Neither case
offers or runs an update. `--disable-smart-routing` also bypasses this routing version check.

For a routed launch, UG applies these overrides.

| Codex field | Routed behavior |
| --- | --- |
| Native v2 collaboration | `non_code_mode_only=false` overrides the saved value only when the flag is off. UG always overrides the root and subagent usage hints with its collaboration guidance. |
| Codex Desktop smart routing | Desktop enables eligible generated v2 catalogs when routing is on. CLI session catalogs are overridden only when the flag is off. |

A managed catalog is used unchanged, and one with an entry set to `false` blocks routing when the flag is off.
`ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS=1` keeps native code mode for the routed root: the
saved `non_code_mode_only` applies, UG-generated catalog entries keep their own
`multi_agent_tools_in_code_mode`, and that managed catalog no longer blocks routing. The hint
texts stay forced. Presets own the flag and default it to `"0"`; a preset at `"0"` removes
the key from the launched environment, even if the shell exported `"1"`. Set it to `"1"`
in a preset to enable it. Without a selector, a shell value retains its legacy behavior. The saved config
files are unchanged, as are native delegation-mode controls. Requests use the
configured Databricks provider directly. Routed terminal launches, including fresh positional
prompts, retain the app-server interposer for native session controls, current user-instruction
capture, per-turn attribution and startup validation. Caller config overrides reach the engine;
native permissions and profile selection remain with the TUI. First-prompt model selection follows
the selected preset. A routed `ug codex app-server` instead runs that command with UG's
routing settings. Of models, UG passes only the workspace's managed default, or the model
a Model Provider Service or Unity Catalog location launch pins, and a model the caller
passes with `-c` takes precedence. The caller connects its own clients, so
subagents are routed but no interposer or first-prompt routing runs.

Initial prompts work both directly (`ug codex "summarize the diff"`) and with forwarded
flags (`ug codex -- --approve-for-me "summarize the diff"`), including Isaac's leading
flags and `-c` settings. UG's first `--` separates its options from native arguments;
use a second one for a literal command or option prompt, such as `ug codex -- -- help`.
Native utility commands, remote/cloud launches and unknown options are not newly routed.
Single-word prompts are checked against the installed Codex command list so future native
commands stay outside prompt routing. `--no-daemon` remains routable: UG starts a fresh,
dedicated authenticated app-server, and removes only that selector from the remote TUI's
arguments. Literal prompts and option values are preserved. Prompts with `--add-dir` retain their additional directories.
Native `--worktree` launches warn and run without routing.

A program that runs `ug codex app-server` for its own clients can set
`UG_CODEX_CALLER_OWNS_APP_SERVER=1` on that command. UG then treats any launch whose
arguments include `app-server` as an app-server launch, so other Codex options before
`app-server` don't turn routing off. Without it, UG recognizes the launch only when
`app-server` comes first or follows `-c` settings. Set it only on the app-server command.

### Routing-off feedback

Claude's native `/smart-router off` and Codex's native `$smart-router off` need
no feedback text or upload wait. When feedback is enabled,
they hand off session context to `isaac feedback --automatic-observation`, subject
to Isaac's collection permissions, sampling audience, launch opt-in and limits.
Isaac sets `ISAAC_SMART_ROUTER_FEEDBACK` from its rollout setting or the user's
override. Values `1`, `true`, `yes`, and `on` enable it, ignoring case and surrounding
whitespace; other values disable it. Routing presets and on/off toggles leave it unchanged.

Collection requires an Isaac build supporting `feedback --automatic-observation`. Builds
without that option still turn routing off but do not capture these events.
Capture failures never prevent off. Disabled or unavailable collection does not
open a feedback form.
Set `ISAAC_FEEDBACK_SAMPLING_DISABLED=1` before launch to suppress the automatic
handoff in UG as well as capture in Isaac. UG also accepts `true`, `yes`, and `on`
for this opt-out, ignoring case and surrounding whitespace.

The model picker and direct CLI retain their existing feedback rules.
`SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING=1` skips their feedback requirement;
unset or any other value preserves it. The model picker and CLI do not collect
automatic observations. The prompt exemption does not disable manual `/isaac-feedback`.

Earlier prompt-exempt launches sent no feedback on off. With automatic capture,
their native off commands can collect session context when the permissions above
allow it. The prompt exemption alone does not opt out of sampling; use the sampling
opt-out above. Updating UG does not expand Isaac's audience or grant launch opt-in.

Omnigent launches (`ISAAC_LAUNCH_MODE=omni`) are exempt from the manual-reason
requirement. Codex's direct CLI still requires `--feedback-collected`, regardless
of the feedback setting. After Omnigent has saved feedback, Claude's native
`/smart-router off --feedback-collected` suppresses duplicate automatic capture in
Omni mode; other launch modes ignore the marker.

Smart Router toggles keep every conversation loaded and do not interrupt any turn.
The toggle turn finishes normally with its original routing attribution; the next
main turn receives the new state. UG adds no user prompt or automatic continuation.
Existing subagents keep running with their original attribution; new children,
including descendants spawned by an old child, get the latest state through the
spawn hook. Repeating the current state leaves session controls unchanged.

Backend attribution uses JSON in `x-codex-turn-metadata`. A `ug codex` launch adds
`default_model` — the default model set in Codex's settings: the workspace's published
default, or the `model` key in Codex's config files (managed config, then ug's profile
file, then the user's `~/.codex/config.toml`). It is fixed at launch as a static `-c`
entry (a native `/model` switch never rewrites it), and it is absent when no settings
model exists — a caller's `-m`/`--model`, a `-c model=` override, a `-p` profile and ug's
own pins never feed it.
Every routed Codex launch also adds `smart_router_recipe_name`.
Main turns add `smart_router_state` (`on` or `off`), except under a routed
`ug codex app-server`, which has no interposer.
The hook stamps child task names with `__sr_on` or `__sr_off`, which Codex places in
`agent_name`. Parse only the final path segment: `/root/old__sr_on/new__sr_off`
means off for that grandchild. A child's marker takes precedence over main state.
Off is recorded as `DISABLED`; on uses the recipe name. Older clients can fall back
to `Databricks-Smart-Router-Recipe`. These values describe client-requested routing,
not proof that the router selected a different model. Native internal agents that
bypass `spawn_agent` have no guaranteed marker. Reserve `smart_router_state` for
per-turn metadata; a static Codex `responses_api_metadata` entry with that name
would override dynamic values.

Routed Codex terminal sessions show `smart router` with a green `ON` or gray `OFF`
badge beside the current model, directory, and remaining context. The indicator
stays visible when routing is off, as Claude's prompt hint does. The MCP status-line
provider API ships in stable Codex 0.171.0 and still requires its experimental
feature flag, which UG supplies for that launch.

The indicator reads the same session controls as routing on each refresh, including
after `$smart-router off` and `$smart-router on`. Unreadable controls show
`smart router UNKNOWN` until a later refresh succeeds. Each launch has its own
local provider and controls file. UG enables and selects its footer for that launch
only; saved status-line settings and other MCP servers are preserved. The selected
footer replaces the normal footer's item layout for that session. This does not add
an indicator to the Codex desktop app or other app-server clients.

For validation and upgrade behavior, see
[Codex Smart Router footer](docs/codex-smart-router-statusline.md).

### Headless Codex smart routing

Local `ug codex exec` (also `e`, `exec resume`, and `exec fork`) supports
subagent smart routing, including the Engineering orchestration, router-policy and
routed-effort presets. For example:

```bash
SMART_ROUTER_CONFIG_VERSION=subagent_orch_v0_router_policies_v1_routed_effort_v0 \
  ug codex -- exec --json "Delegate a small task, then report its result."
```

UG launches native exec with its routing hooks and recipe metadata. Arguments,
stdin, pipes, JSONL stdout, stderr, exit status and signals retain native exec behavior.
Native hook trust and administrator restrictions still apply: UG never bypasses
hook approval. Approve the reviewed hooks in an interactive session first, or use
administrator-provisioned hooks. Unsupported or unidentifiable Codex versions warn
on stderr and run native exec without routing or an upgrade prompt.

First-prompt model-switching and Auto-picker presets also warn on stderr and run
exec unrouted, including when inherited from managed configuration or legacy
routing flags. Select a supported subagent-only preset to route headless tasks.
The main model stays native, including on resume. Exec has no TUI footer, per-turn
`smart_router_state` interposer updates, or native savings display/accounting.
Supported exec presets use the standing orchestration workflow without per-prompt
route selection. Remote,
Cloud, OSS/local-provider, `--no-subagents`, help and review commands keep their
existing unrouted path.
`--disable-smart-routing` keeps ordinary exec behavior.

### Smart Router Orchestrator

Use `SMART_ROUTER_CONFIG_VERSION` at launch to select a smart-routing configuration.
Each version defines separate Claude Code and Codex flag mappings. The Replaces column
names the predecessor a new revision succeeds; the managed default stays
`subagent_orch_v0_router_policies_v3`. The Claude-only
versions disable routing for Codex:

| Version | Replaces | Routed agents | Subagent routing | First-prompt routing | Orchestrator | Auto picker | Subagent model details | Routed effort | Per-prompt route | Attachment context |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `first_prompt_and_subagent_no_orch_v0` |  | Claude, Codex | On | On | Off | Off | Shown | Off | Off | Off |
| `first_prompt_and_subagent_orch_v0` |  | Claude, Codex | On | On | On | Off | Shown | Off | Off | Off |
| `first_prompt_and_subagent_orch_v1` | `first_prompt_and_subagent_orch_v0` | Claude, Codex | On | On | On | Off | Shown | On | On | On |
| `first_prompt_and_subagent_orch_v0_routed_effort_v0` |  | Claude, Codex | On | On | On | Off | Shown | On | Off | Off |
| `subagent_only_v0` |  | Claude, Codex | On | Off | Off | Off | Shown | Off | Off | Off |
| `subagent_only_v1` |  | Claude, Codex | On | Off | Off | Off | Shown | Off | Off | Off |
| `subagent_only_v2` | `subagent_only_v1` | Claude, Codex | On | Off | Off | Off | Shown | On | Off | On |
| `subagent_orch_v0` |  | Claude, Codex | On | Off | On | Off | Shown | Off | Off | Off |
| `subagent_orch_v1` |  | Claude, Codex | On | Off | On | Off | Shown | Off | Off | Off |
| `subagent_orch_v2` |  | Claude, Codex | On | Off | On | Off | Shown | Off | Off | Off |
| `subagent_orch_v3` | `subagent_orch_v1`, `subagent_orch_v2` | Claude, Codex | On | Off | On | Off | Shown | On | On | On |
| `subagent_orch_v0_blind_subagent_model` |  | Claude, Codex | On | Off | On | Off | Hidden | Off | Off | Off |
| `subagent_orch_v1_blind_subagent_model` | `subagent_orch_v0_blind_subagent_model` | Claude, Codex | On | Off | On | Off | Hidden | On | On | On |
| `subagent_orch_v0_router_policies_v1` |  | Claude, Codex | On | Off | On | Off | Shown | Off | Off | Off |
| `subagent_orch_v0_router_policies_v2` | `subagent_orch_v0_router_policies_v1` | Claude, Codex | On | Off | On | Off | Shown | On | On | On |
| `subagent_orch_v0_router_policies_v2_fail_closed` |  | Claude, Codex | On | Off | On | Off | Shown | On | On | On |
| `subagent_orch_v0_router_policies_v3` | `subagent_orch_v0_router_policies_v2` | Claude, Codex | On | Off | On | Off | Shown | On | On | On |
| `subagent_orch_v0_router_policies_v3_compact_root_v0` | `subagent_orch_v0_router_policies_v3` | Claude, Codex | On | Off | On | Off | Shown | On | On | On |
| `subagent_orch_v0_router_policies_v3_compact_root_v1` | `subagent_orch_v0_router_policies_v3_compact_root_v0` | Claude, Codex | On | Off | On | Off | Shown | On | On | On |
| `subagent_orch_v0_router_policies_v3_compact_codex_v0` | `subagent_orch_v0_router_policies_v3` | Claude, Codex | On | Off | On | Off | Shown | On | On | On |
| `subagent_orch_v0_router_policies_v1_routed_effort_v0` |  | Claude, Codex | On | Off | On | Off | Shown | On | Off | Off |
| `subagent_orch_v0_blind_subagent_model_router_policies_v1` |  | Claude, Codex | On | Off | On | Off | Hidden | Off | Off | Off |
| `first_prompt_and_subagent_orch_v0_router_policies_v1` |  | Claude, Codex | On | On | On | Off | Shown | Off | Off | Off |
| `subagent_orch_v0_claude_only` |  | Claude | On | Off | On | Off | Shown | Off | Off | Off |
| `subagent_orch_v0_blind_subagent_model_claude_only` |  | Claude | On | Off | On | Off | Hidden | Off | Off | Off |
| `subagent_auto_v0_claude_only` |  | Claude | On | Off | On | On | Hidden | Off | Off | Off |
| `subagent_auto_v0` |  | Claude, Codex | On | Off | On | On | Hidden | Off | Off | Off |
| `first_prompt_and_subagent_orch_v0_claude_only` |  | Claude | On | On | On | Off | Shown | Off | Off | Off |
| `subagent_orch_savings_v0_blind_subagent_model` |  | Claude, Codex | On | Off | On | Off | Hidden | Off | Off | Off |
| `subagent_orch_savings_v1_blind_subagent_model` |  | Claude, Codex | On | Off | On | Off | Hidden | Off | Off | Off |
| `subagent_orch_savings_v2_blind_subagent_model` | `subagent_orch_savings_v1_blind_subagent_model` | Claude, Codex | On | Off | On | Off | Hidden | On | On | Off |
| `subagent_orch_savings_v0_blind_subagent_model_routed_effort_v0` |  | Claude, Codex | On | Off | On | Off | Hidden | On | Off | Off |
| `subagent_orch_savings_v0_blind_subagent_model_routed_effort_v1` |  | Claude, Codex | On | Off | On | Off | Hidden | On | On | Off |
| `subagent_auto_savings_v0` |  | Claude, Codex | On | Off | On | On | Hidden | Off | Off | Off |
| `subagent_auto_savings_v0_claude_only` |  | Claude | On | Off | On | On | Hidden | Off | Off | Off |

Savings no longer distinguishes these selectors. The historical Auto savings names match
`subagent_auto_v0` and `subagent_auto_v0_claude_only`; the blind savings v0 and v1 names
match `subagent_orch_v0_blind_subagent_model` and
`subagent_orch_v0_blind_subagent_model_router_policies_v1`, respectively. The other blind
savings revisions retain combinations of policy and routed-effort settings without a
matching non-savings selector. The default `subagent_orch_v0_router_policies_v3` has the
same routing settings and revision capabilities as `subagent_orch_v0_router_policies_v2`.
The opt-in `subagent_orch_v0_router_policies_v3_compact_root_v0` keeps those routing
settings but shortens Claude's root Agent tool description and standing hook context. Codex
and the default revision are unchanged. The opt-in
`subagent_orch_v0_router_policies_v3_compact_codex_v0` instead keeps Claude and routing
unchanged and delivers a compact Codex workflow, its owner contract, and a pointer to the full
workflow. Legacy per-model plugin entries remain available to legacy routing hooks.
The opt-in `subagent_orch_v0_router_policies_v3_compact_root_v1` revision materializes
`CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES=1` for Claude preset callers and routed launches,
disabling summary requests. A private `UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL` marker restores
the prior setting for nested agents. A nested re-export of the same `1` cannot be distinguished
from inheritance; a changed value is preserved. Codex and Cowork do not set the flag.

<a id="fail-closed"></a>`subagent_orch_v0_router_policies_v2_fail_closed` keeps V2's routing, routed effort, and attachment context. While routing is on, Claude handles spawns as follows:

- Routing failure or discarded late pick: deny when the prompt, description, or message is plaintext, even beside an encrypted prompt. A hook that prints nothing yields a deny without an audit row. A denial's audit row is marked `unselected`, and `/smart-router logs` lists it as `denied`.
- Empty model catalog: keep an earlier saved pick or the original settings. A saved-pick lookup that misses the ten-second routing wait denies the spawn.
- Root forks and resumes keep native behavior; nested forks and resumes run existing refusal checks, then keep their inherited or resumed model.
- Explicit model: the spawn keeps it.
- No `tool_use_id`: the mod cannot apply a pick, so it denies the spawn and audits the pick as unrecordable; routing failure also denies it.
- Codex ignores failure denial and behaves as V2.
- Routing state: if the mod cannot read it, the hook decides; a late read keeps the original settings. Read as on, a routing failure denies the spawn.

For Codex Auto, launch with
`SMART_ROUTER_CONFIG_VERSION=subagent_auto_v0 ug codex`.
The native `/model` menu shows Auto first. Selecting it opens a main-model choice followed
by that model's supported reasoning efforts. Canceling either choice keeps the current model,
effort, and routing state. Shift+Tab still switches native modes without opening the picker.
Selecting a specific model turns session routing off. The footer shows Auto and the chosen main model.
The Codex picker is launch-only and requires Codex 0.171.0 or newer.

`first_prompt_and_subagent_no_orch_v0` routes the first prompt and subagents without
orchestration: `ENABLE_SMART_ROUTING_V2=1`, `ENABLE_SMART_ROUTING_SUBAGENT_ONLY=0`, and
`ENABLE_SMART_ROUTER_ORCHESTRATOR=0`. `first_prompt_and_subagent_orch_v0` sets the same
flags with `ENABLE_SMART_ROUTER_ORCHESTRATOR=1`, so the main agent starts on the model routed
from the first prompt with the orchestrator workflow. A routed `ug codex app-server` gets its
subagent routing and orchestrator but, as with any preset, no first-prompt routing.
`first_prompt_and_subagent_orch_v0_claude_only` keeps those flags for Claude and turns all
routing flags off for Codex. The first-prompt policy and routed-effort revisions
also route the first prompt; other versions route subagents only.
`subagent_only_v1` and `subagent_orch_v1` route the same way as their `_v0` versions.

`subagent_orch_v2` is an alias of `subagent_orch_v1`: it keeps those routing flags for
both agents. It previously selected the Codex orchestration runtime relay, which was
removed; existing configurations that name it keep working with the V1 behavior. The
orchestrator hook delivers the complete bundled skill and, when the bundled skill
carries delegated-owner markers, the hash-bound owner contract that the parent
includes in each child brief.

`subagent_orch_v0_claude_only` keeps Claude's `subagent_orch_v0` flags (`0`, `1`, `1`)
and sets all routing flags to `"0"` for Codex, including the runtime flag. Codex uses its
ordinary launch and managed default model, without routing or orchestration.
`--enable-smart-routing` and workspace smart routing keep this version, so Codex stays
unrouted: ug warns and launches it like a plain `ug codex`, without the Smart Router skills
or routing hooks.
`subagent_orch_v0_blind_subagent_model` routes exactly like `subagent_orch_v0` but sets
`ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI=0` for both agents, hiding Claude's routing cards and
Codex's routed-subagent model notice and verification message. Claude's in-progress
"Selecting a model…" indicator still shows, since it names no model. Routing and the
selected subagent models are unchanged. `subagent_orch_v0_blind_subagent_model_claude_only` combines
that hidden display with `subagent_orch_v0_claude_only`'s Codex opt-out.

`subagent_orch_v0_blind_subagent_model` preserves blinded subagent routing and
orchestration. The `subagent_orch_savings_v0_blind_subagent_model_routed_effort_v0`
revision adds routed
reasoning effort. Before a level is applied, it is checked against the selected model's
levels and clamps to the nearest one listed; a custom endpoint gets none. Codex applies
the result to its spawned agent. On the Claude route, levels clamp to `low`, `medium` or
`high`, so a routed `max` arrives as `high`. This preset hides subagent details, so it
does not show the effort on a routing card. Claude's legacy hook records the routed level
without applying it. The native mod applies the routed level whenever the call sets
no effort of its own and the spawn runs the selected model, replacing an inherited
effort on any target, GPT included; an effort in the spawned agent's definition
still wins, because Claude Code applies it. An effort explicitly set on the call
wins over the router's; unlike the Claude mod, Codex preserves an effort already set on its
spawn.
Launch with
`SMART_ROUTER_CONFIG_VERSION=subagent_orch_savings_v0_blind_subagent_model_routed_effort_v0 ug codex`
or `ug claude`.

Where a level applies:

- The router currently proposes only `high` or `max`; other values leave native effort unchanged.
- Codex spawns send the level only for hosted models listed in the catalog.
- Claude's legacy hook records `high` without applying it. The native mod applies
  the routed level when the call sets no effort of its own, whatever model the
  session or the launch ends up running; a routed `max` arrives as `high` on the
  Claude route.
- Cowork never applies the routed effort.

The routed level shows wherever the routed model does: on Claude's routing card,
which names the proposed level beside the selected model and the launched level
beside the launched model, in Codex's routed-subagent notice, and in
`/smart-router logs`, which lists the level the router requested beside the
selected model for every harness.

A preset owns the flag at launch, so opting back out means launching the preset
without the revision — `subagent_orch_v0_blind_subagent_model`. With no
version selector, `ENABLE_SMART_ROUTING_EFFORT=1` turns effort on only for a
launch whose routing is already on — `ENABLE_SMART_ROUTING_V2` or
`ENABLE_SMART_ROUTING_SUBAGENT_ONLY` at `1` — unless `--enable-smart-routing`
or managed routing selects the default preset. With the revision
selected, the version owns the flag, so a raw `ENABLE_SMART_ROUTING_EFFORT=0` has no
effect — but a session's explicit `0` override, applied after the version, still turns
effort off.
`first_prompt_and_subagent_orch_v0_routed_effort_v0` and
`subagent_orch_v0_router_policies_v1_routed_effort_v0` enable routed effort while
otherwise preserving their respective base versions. Routed effort follows the
table's Routed effort column; a preset with the column Off turns effort off,
overriding `ENABLE_SMART_ROUTING_EFFORT=1`.

The orchestrator uses the selected revision's Per-prompt route. A prompt-time
verdict delegates the turn to a cheaper owner or runs it natively. A native verdict applies
to that turn only; on a revision with the per-prompt route it still honors an explicit
request for a subagent, a named agent, or a named model, while a session routed only by
the first-prompt hold — a first-prompt-routing preset without the per-prompt route, or a
no-selector V2 session without the legacy `ENABLE_SMART_ROUTER_PROMPT_ROUTE=1` opt-in — keeps
the no-spawning instruction. A route that produces no verdict — a failed or refused router
call, or a missing root model or rate — returns to the standing orchestration workflow; a
verdict that cannot be published — the pick or delegate marker cannot be written, or the
skill cannot be read — runs the turn natively instead. Existing V2 first-prompt routing
keeps its launch hold; routing and orchestration switches still gate all prompt-time
decisions.

The shipped `subagent_orch_savings_v0_blind_subagent_model_routed_effort_v1` opt-in and the
other per-prompt-route revisions carry the route with their selection. Existing no-selector
orchestrated sessions — an unknown selector is a no-op — retain
`ENABLE_SMART_ROUTER_PROMPT_ROUTE=1` until that flag's retirement. A session's explicit
`0` override turns the route off wherever the first-prompt hold does not already own the
prompt; on a first-prompt-routing preset the hold keeps routing, and the override only
keeps the native verdict's no-spawning instruction. Select a revision without the
per-prompt route to keep the standing workflow. Managed routing selects
`subagent_orch_v0_router_policies_v3` by default, which carries the per-prompt route. Launch the shipped opt-in with
`SMART_ROUTER_CONFIG_VERSION=subagent_orch_savings_v0_blind_subagent_model_routed_effort_v1 ug codex`
or `ug claude`.

A pinned or headless launch drops the per-prompt route and its prompt-price wait for
revisions without a first-prompt hold (for example the opt-in above and `subagent_orch_v3`).
A hold revision (any `first_prompt_and_subagent_orch_*` preset) keeps routing every prompt on
pinned interactive launches and headless Claude launches, and `first_prompt_and_subagent_orch_v1`, whose revision
also carries the per-prompt route, waits for prices. The hook still supplies the standing workflow.

- Pinned: an explicit root model (`--model`, `-m`), a Codex `-c model=...` or `-c profile=...`
  override, or a Codex `-p`/`--profile`.
- Headless: Claude `-p`/`--print`, or Codex `exec`, `e` or `review`.
- Codex exec: hold and Auto presets warn and run unrouted; supported subagent-only
  presets retain subagent routing without per-prompt routing. Review stays unrouted.
- Codex app-server: its `-c model=...`, `--model` and `-p/--profile` name only its default
  root or the machine's own config, so its client threads keep the per-prompt route.
- `ENABLE_SMART_ROUTER_PROMPT_ROUTE=1` applies only to a launch with no revision selector, and
  never to a pinned or headless one.

`subagent_orch_v0_blind_subagent_model_router_policies_v1` adds the `router-policies-v1`
policy layer to blinded subagent selects.

Attachment context follows the selected revision's Attachment context column above. A capable
revision sends metadata from an installed resolver at `~/.local/share/attachment-context/resolver.py`
(or in `ATTACHMENT_CONTEXT_DIR`) with first-prompt and subagent `routes:select` calls as
`route_selector.config.smart_router.attachment_context`. The resolver receives prompt text,
so install only one you trust. Its 2.5-second budget comes out of the routing request's own
timeout; a missing, failing or slow resolver leaves the field out. The retired
`ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT` flag enables it only on a launch with no known selector
and routing on; an exported off value, or an off value stored in the session controls, always opts the process out. Remove the resolver or select a revision without attachment
context for a durable opt-out. Earlier revisions send no attachment context; the managed default, `subagent_orch_v0_router_policies_v3`, sends it.
On POSIX hosts the resolver loads only when the file, every ancestor up to `/`, every symlink
on the path and in its chains (file and directory hops, each hop's target and holder) pass these
checks, as ssh's StrictModes walks, on mode bits only (POSIX ACLs are not read). A symlink
itself is checked for its owner only. Windows skips these checks and loads the resolver as before.

- Owned by the current user or root.
- Not world-writable, except root-owned sticky directories such as `/tmp`.
- Not group-writable, unless the group follows the user-private-group convention, which needs
  no account enumeration: its gid is your uid, it is named after you, and only you are listed
  in it. Fedora and RHEL's default 0775 `~/.local/share/attachment-context` passes; a group
  with another listed member, or one whose gid is not your uid (`users`, macOS's `staff`),
  refuses. An account an admin gave your uid as its primary gid is not detected.

A refusal drops only attachment context and prints one notice, once, until fixed, naming the
path and a command (`chmod go-w`, with `sudo` for a root-owned one, or `chown`). It appears at launch, or at `ug configure` for
Cowork, where a resolver changed later needs a reconfigure to show it again. Desktop hooks get
no shell environment, so Cowork checks the default `~/.local/share/attachment-context`, not
`ATTACHMENT_CONTEXT_DIR`.
A resolver that is missing, a dangling link or a loop is skipped without a notice; a path or
symlink chain the walk cannot read or verify refuses with a notice naming the component it was
examining.
Cowork saves its revision and opt-out whenever it is configured, including MCP and skill
refreshes and `cowork-smart-routing on`; a later configure with the flag unset keeps a saved
opt-out, and exporting a true value clears it; `ug revert` removes the saved opt-out, and `ug cowork-smart-routing status` reports it. Older Cowork configurations without a
revision send no attachment context; reconfigure to select the new behavior.

For Auto on both agents, use `subagent_auto_v0`. `subagent_auto_v0_claude_only`
leaves Codex routing off. Claude's baseline is the real
main model selected in Auto, including a saved static-catalog choice.
An `https://` `SMART_ROUTER_USAGE_BASE_URL` adds a `Full session breakdown` link
(`<base-url>/sessions/<session-id>`) just above the requests table of every smart-router usage command's output (Claude,
Claude Desktop, Codex).
In Claude, `/smart-router usage` shows costs, savings and the request log; `/usage`
keeps Claude's original screen. Codex shows the estimate in the existing Smart
Router footer and offers the same report through `$smart-router usage`. The Codex
report covers completed turns and excludes its own command. Both use accepted
token usage and cached endpoint prices. In supported sessions, savings accounting
follows routing: an unrouted agent, including Codex under a Claude-only preset, does not
record savings. Turning routing off stops accounting.

**Upgrade note:** The former savings-only opt-out is removed without a deprecation period.
After upgrading, savings accounting always follows routing in supported sessions: routed
launches record accepted usage and refresh rates using the existing workspace token. To stop
accounting, turn routing off.

Each Claude launch has its own controls and price files, removed on normal exit.
Usage totals persist per workspace and native session for `ug claude --resume`.
Saving totals removes other snapshots and interrupted-write files in that workspace
that have not been written for 30 days; resuming an expired snapshot starts fresh accounting.
Codex keeps separate workspace/session totals and uses exact native response events.
Cold Codex resume hides the estimate because those events cannot be enabled on that
API in Codex 0.171.0. Interrupted turns and native errors also leave usage incomplete,
so the estimate stays hidden for that conversation. Compaction tokens are excluded from
Codex costs and savings. Start a new conversation for a fresh estimate. See
[Codex savings and limits](docs/codex-smart-router-statusline.md#savings-estimate).

```bash
SMART_ROUTER_CONFIG_VERSION=subagent_orch_v0_blind_subagent_model ug claude
SMART_ROUTER_CONFIG_VERSION=subagent_orch_v0_blind_subagent_model ug codex
SMART_ROUTER_CONFIG_VERSION=subagent_auto_v0 ug codex
SMART_ROUTER_CONFIG_VERSION=subagent_auto_v0_claude_only ug claude
```

Managed smart routing offers an upgrade when Codex is too old. If the upgrade is declined,
fails, or leaves Codex too old, the same launch warns and continues without smart routing.
An unknown version or a ChatGPT subscription relay also falls back, without an upgrade
prompt. Explicit routing requests still require a supported version and direct provider.

`SMART_ROUTER_NAME` still selects the router independently of the preset.

Smart-routed Claude and Codex sessions install `smart-router`. The `subagent_auto_savings_v0`, `subagent_auto_v0`, `subagent_orch_v0`,
`subagent_orch_v1`, `subagent_orch_v2`, `subagent_orch_v0_blind_subagent_model`,
`first_prompt_and_subagent_orch_v0` and its routed-effort revision,
`subagent_orch_v0_router_policies_v1` and its routed-effort revision,
`subagent_orch_v0_blind_subagent_model_router_policies_v1`,
`first_prompt_and_subagent_orch_v0_router_policies_v1`, and
`subagent_orch_v0_router_policies_v2`, `subagent_orch_v0_router_policies_v2_fail_closed`,
`subagent_orch_v0_router_policies_v3`, its `subagent_orch_v0_router_policies_v3_compact_root_v0`,
`subagent_orch_v0_router_policies_v3_compact_root_v1` and
`subagent_orch_v0_router_policies_v3_compact_codex_v0` revisions,
`subagent_orch_savings_v0_blind_subagent_model` and `subagent_orch_savings_v1_blind_subagent_model`
versions also activate the bundled `smart-router-orchestrator` skill.
`--enable-smart-routing` and workspace smart routing
select `subagent_orch_v0_router_policies_v3`, which installs both skills for Claude and Codex. An explicit
Claude-only version still leaves Codex unrouted. For example:

```bash
SMART_ROUTER_CONFIG_VERSION=subagent_orch_v2 ug codex
```

Spawns that name a model are no longer routed: a subagent spawn that names a model in its
tool input (for example `model: "opus"`) keeps that model. Blank values and `inherit` still
route.

Claude Code, Codex and Cowork limit each spawn's routing wait to ten seconds, except as noted below. That wait covers authentication, model validation and attachment lookup in all three; in Claude Code it also covers root publication.
- A late pick or no answer by the deadline leaves the spawn with its original settings, except for [fail-closed spawns](#fail-closed).
- A refusal (the price gate denying a spawn) that lands late is enforced in Claude Code and Codex, which block the spawn. Codex enforces it only when the pick arrived in time and the gate's check lands within one more second; otherwise the spawn keeps its original settings. Cowork has no price gate; the spawn keeps its original settings.
- The Claude Code mod releases the spawn at the cutoff, even while its hook is still starting.
- If the Claude Code mod cannot read a start time, eligible fail-closed spawns still use a ten-second cutoff timer. Other revisions use a flat five-second routing window after the root wait and keep a late pick.

The `subagent_orch_v0_router_policies_v1` (including its routed-effort revision),
`subagent_orch_v0_blind_subagent_model_router_policies_v1`, and
`first_prompt_and_subagent_orch_v0_router_policies_v1` versions additionally attach the
server's `router-policies-v1` routing policy layer to `routes:select` requests — subagent
selects for the first two, and both first-prompt and subagent selects for the third. The
`subagent_orch_v0_router_policies_v2`, its `subagent_orch_v0_router_policies_v2_fail_closed`
revision, the default `subagent_orch_v0_router_policies_v3`, and its
`subagent_orch_v0_router_policies_v3_compact_root_v0`,
`subagent_orch_v0_router_policies_v3_compact_root_v1` and
`subagent_orch_v0_router_policies_v3_compact_codex_v0` revisions attach it to subagent selects as well, so the router can honor per-request model preferences (for example, PR
reviews to Opus/Sol or a user's explicit model request):

```bash
SMART_ROUTER_CONFIG_VERSION=subagent_orch_v0_router_policies_v1 ug claude
```

The version takes precedence over conflicting legacy flags. Once the agent is selected,
UG expands its mapping into
`ENABLE_SMART_ROUTING_V2`, `ENABLE_SMART_ROUTING_SUBAGENT_ONLY`,
`ENABLE_SMART_ROUTER_ORCHESTRATOR`,
`ENABLE_SMART_ROUTER_AUTO_MODE`, and
`ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI` for the launched session. The display flag is `0`
for Claude Auto, the blind orch v0 versions (both agents for the shared one), and `1`
for every other version/agent mapping. Without a known version,
setting it to `0` hides Claude's routed-subagent selections, reasons, timers and cards, and
Codex's routed-subagent notice and verification message; the in-progress "Selecting a
model…" indicator still shows, since it names no model. Unset or `1` preserves the visible
behavior. It does not change routing or the model a subagent uses. When the version is
unset or empty, the routing and orchestrator flags retain their legacy behavior,
including first-prompt routing through `ENABLE_SMART_ROUTING_V2=1`. The Auto flag is
derived only from its config version and cannot enable Auto independently. Unknown versions are ignored:
no preset is applied, the inherited environment is unchanged, and commands continue normally.
`--disable-smart-routing` and session on/off controls apply after expansion;
`--enable-smart-routing` and workspace smart routing keep a known version.
Ordinary launches keep routing and orchestration off unless enabled explicitly or by workspace policy.

Version names require an explicit suffix. Future revisions use new `_v1`, `_v2`,
etc. names without changing existing versions.

Version definitions require both Claude and Codex mappings and fail validation at module import if any flag in
`SMART_ROUTING_ENV_KEYS` is missing, has a value other than `"0"` or `"1"`,
or an unknown flag is present. Register new managed flags in that tuple and
explicitly set them for both agents in every version.

Use `ug codex` in the same command for Codex. Smart Router Orchestrator assigns bounded work
to explorer, researcher, worker, tester, and reviewer roles while the root plans,
integrates, and verifies results. Easy tasks and explicit requests not to delegate
stay in the root.

Claude and Codex routing panels add `[orchestrator on]` to the `Subagent` line
only when orchestration is active. When it is off, they show the normal subagent
name. The label reports the session mode; it does not identify whether a particular
delegation came from the workflow or an explicit user request.

Once opted in, orchestration follows the existing smart-routing launch eligibility
and session controls. Turning Smart Router off through its skill stops new automatic delegation;
turning it on restores orchestration only in opted-in sessions. Explicit user
requests for subagents still use normal harness behavior while routing is off.
If Codex cannot read or write the private session controls due to permissions, the skill requests native
approval for the exact toggle command. Declining leaves routing unchanged;
the directory permissions and sandbox configuration are preserved.
Other write failures, such as a full disk, report the underlying error without
requesting approval.
Stored skill files do not activate orchestration without an opted-in configuration,
or in non-routed sessions. Existing Isaac pilot gating
and UG launch exclusions still apply.

Hooks refresh orchestration state before each prompt and after compaction. A
state change made outside the conversation is observed at the next hook; model
routing still checks the controls for each subagent.

UG supplies its own hooks; Codex combines them with existing hooks and applies
project trust. Smart routing selects subagent models; separate role-model
preferences are ignored and their files are left untouched. See the bundled
[Smart Router Orchestrator documentation](skills/smart-router-orchestrator/README.md) for details.

### Smart Router demo and doctor

Run a side-by-side comparison in your configured Unity Gateway workspace.
Use Claude Code by default or add `--codex`. Both require a configured, supported
agent with Databricks-hosted models. Use `--profile NAME` or `--workspace URL`
to require a specific installed target. A mismatch stops before sign-in. Use
`ug configure` to switch workspaces.

```sh
ug smart-router doctor --all-harnesses
ug smart-router demo
ug smart-router demo --codex
ug smart-router demo tasks
ug smart-router demo --tasks t2,t3
ug smart-router demo --all
```

**Doctor** uses the installed agent's actual launch options and the current
recipe's `routes:validate` verdict. It makes no inference or pricing requests.
Use `--verbose` for model names, `--codex` for Codex alone or `--json` for
machine-readable results. When the gateway returns alternatives, they are
options for meeting recipe requirements. The recipe can accept a subset.
Eligibility alone cannot establish model invocation permissions.

**Demo preflight** discovers the worker pool independently of the installed
picker. It checks visible `system.ai` services with `routes:validate` in batches
of up to 50 and keeps the recipe's eligible options for the selected agent.
There is no provider allowlist. It snapshots USD rates and sends tiny **billable**
access probes only for the eligible models. It lists exclusions for models whose
API explicitly rejects the agent's protocol, then validates the exact remaining
pool. Missing rates, unsupported recipes and failed access checks block the demo.
`--skip-missing` permits excluding failed non-main probes only if the final pool
still validates. Run `ug smart-router demo preflight --verbose` (optionally
`--codex`) to check access without launching coding sessions. Above 25 probes,
confirm the count interactively or pass `--yes`.

**What runs** · The quick comparison traces a setting, tests coupon boundaries,
repairs pagination and adds an export preview. `--all` runs all ten
[Tinyledger tickets](demo/smart-router/README.md#tasks). Each side starts with
a separate copy of the same project per ticket. The demo explicitly delegates
one worker per ticket. With routing off the main model does the work. With
routing on the Gateway's `routes:select` chooses from the validated pool.
On both sides the same main model reviews the result and can correct it.
This measures a controlled workflow. It does not measure how often an agent
would decide to delegate in an ordinary interactive session.

The [demo manifest](demo/smart-router/manifest.toml) sets the default main model for each agent.
Override both sides with `--model system.ai.MODEL` from the recipe.
The run uses three concurrent tickets per side by default (`--concurrency`).
Agents and verifiers execute local code with your permissions. The sample
project is isolated in fresh working directories, which are not a security
sandbox. `--yes` confirms execution and probe costs for unattended runs.
The demo reuses the installed configuration. Interactive sign-in may save
or refresh authentication credentials.

**Follow a run** · Interactive demos open a local browser view that refreshes
during execution and becomes an offline summary. Use `--no-open` for the terminal
only. JSON and noninteractive runs open the browser only with `--open`. Expand any ticket to see the
router's rationale, worker and review costs and verification results.
In a second terminal, watch a task or reopen a completed report.

```sh
ug smart-router demo watch --arm on --task t2
ug smart-router demo report --open
ug smart-router demo report RUN_ID --json
```

Runs live under `~/.ucode/smart-router/demo/<run-id>/`. Keep raw transcripts,
working copies and JSON diagnostics private. The standalone `report.html`
includes task names, model selections, router rationales and measurements.
Development checkouts use the local contents of `demo/smart-router/`.
Installed releases fetch the matching release tag and defer fetching verifiers
until agents stop. Agents never receive the reference solutions.

**Interpreting cost** · Both sides use the same Gateway rate snapshot and
observed token counts, including review. Claude reports per-model usage.
Codex reports turn usage, attributed to the explicitly requested model when
the event omits its identity. The default observed limit is $5 per side
(`--max-cost-per-arm`). In-flight work can exceed the limit, particularly
when Codex only reports usage at turn completion. Probe costs are separate.
Incomplete sessions, missing routing evidence and partial accounting suppress
the delta. Positive ON minus OFF means a cost increase. Check task outcomes
alongside cost because a cheaper run can fail checks. One comparison describes
this sample workload and can vary across runs.

## Managed Files

`ug` backs up files before overwriting them. `ug revert` restores backups.

| Tool | Managed files |
|------|---------------|
| Codex | `~/.codex/ucode.config.toml`, shared catalog reference in `~/.codex/config.toml`, `~/.ucode/codex-model-catalog.json`, `/etc/codex/managed_config.toml`, `/etc/codex/config.toml`, and `/etc/codex/ug-model-catalog.json` (Linux and macOS), `C:\ProgramData\OpenAI\Codex\requirements.toml`, `C:\ProgramData\OpenAI\Codex\config.toml`, and `C:\ProgramData\OpenAI\Codex\ug-model-catalog.json` (Windows, written only from an elevated terminal; `requirements.toml` enforced by Codex 0.156.0 and later) |
| Claude Code | `~/.claude/ucode-settings.json`, `~/.claude.json`, `/etc/claude-code/managed-settings.json` (Linux), `/Library/Application Support/ClaudeCode/managed-settings.json` (macOS), `C:\Program Files\ClaudeCode\managed-settings.json` (Windows, written only from an elevated terminal) |
| Gemini CLI | `~/.gemini/ucode.env`, `~/.ucode/.gemini-home/.gemini/settings.json` |
| OpenCode | `~/.ucode/opencode-xdg/opencode/opencode.json`, `~/.ucode/opencode-xdg/opencode/plugin/ucode-auth.js`, admin keys merged into `/etc/opencode/opencode.json` (Linux), `/Library/Application Support/opencode/opencode.json` (macOS), or `C:\ProgramData\opencode\opencode.json` (Windows, written only from an elevated terminal) |
| Kilo | `~/.ucode/kilo-xdg/kilo/kilo.json`, `~/.ucode/kilo-xdg/kilo/plugin/ucode-auth.js`, admin keys merged into `/etc/kilo/kilo.json` (Linux), `/Library/Application Support/kilo/kilo.json` (macOS), or `C:\ProgramData\kilo\kilo.json` (Windows, written only from an elevated terminal) |
| GitHub Copilot CLI | `~/.copilot/ucode.env`, `~/.copilot/mcp-config.json` (or `$COPILOT_HOME/mcp-config.json`) |
| Pi | `~/.ucode/pi-home/.pi/agent/models.json`, `~/.ucode/pi-home/.pi/agent/settings.json` |
| Antigravity CLI | `~/.gemini/config/skills.json` (adds `~/.agents/skills`), `~/.gemini/config/mcp_config.json` (ug's MCP servers only); the gateway is set per launch through `AGY_LLM_GATEWAY_*` variables |
| Cursor Agent | `~/.cursor/mcp.json` |
| VS Code (Copilot Chat) | ug's `databricks.unity-gateway-<version>` extension under `~/.vscode/extensions/` (or `~/.vscode-insiders/extensions/`), including the `ug-config.json` inside it; installed by `ug configure --agents vscode`, uninstalled by `ug revert`; your `settings.json` is never edited |
| Unity Gateway | `/etc/unitygateway/managed-settings.json` (Linux and macOS), `~/.ucode/refresh_ts.json`, `~/.ucode/managed-state.json`, `~/.ucode/managed-backups/` |

Workspace policy is root-owned but readable without sudo. Configure installs it only when the
workspace publishes a policy; launches check for updates every five minutes. Launches never
write workspace policy, even as root: they warn about changes and keep the installed policy
until `ug configure` (by an administrator or an IT provisioning run) updates it. Each distinct pending change warns once.
The installed workspace is authoritative: selecting a different one fails launch instead of
falling back to unmanaged behavior.
Refresh timestamps and pending-change hashes live in user-owned `~/.ucode/refresh_ts.json`,
not in the protected policy file.
This policy is separate from agent-file backups and is not removed by `ug revert`.
See [managed workspace policy](docs/managed-workspace-policy.md) for permissions and trade-offs.
Managed policy headers must not contain secrets: the policy is readable by all local users.

### Codex Desktop smart routing

For controls inside an open Desktop chat, quit Desktop once and launch it through
Unity Gateway. On macOS:

```bash
ug chatgpt-desktop --app "/Applications/Codex.app/Contents/MacOS/Codex" \
  --native-cli "/Applications/Codex.app/Contents/Resources/codex"
```

On native Windows, use the same command with absolute paths to the installed
Desktop application executable and that app's bundled Codex executable. Keep
paths quoted. Install or upgrade UG normally so its `ug-codex-desktop` executable
is available beside `ug`.

Start a new chat after this first launch. Use exactly `$smart-router on`,
`$smart-router off`, or `$smart-router status` inside that chat. On validates the
eligible model list before enabling routing. Off needs no reason or restart;
already-running children may finish. Repeating a setting is harmless. Status
reads effective state and saved validation failures without changing settings
or validating. Each chat has its own controls. The command turn retains its
starting attribution; the next user turn and newly spawned children reflect
the selected state. Earlier work and the parent model remain unchanged.
Desktop keeps ownership of notification, MCP and interface settings. Session
binding checks protect routing configuration and permissions without treating
unrelated native setting updates as a workspace change.
Adapter-owned chats enable native MultiAgent V2 for that thread, including while
routing is off, so named children can retain their routing attribution. This does
not write saved settings. V2 uses `task_name` and `fork_turns`: its default `all`
inherits conversation history; `none` starts fresh. V1's `fork_context` argument
does not apply. Pinned native UI and usage checks must verify these fork semantics
and child attribution; component checks alone do not establish native acceptance.
For a verified bound child, UG stamps only the public task name when the assignment
is protected. It preserves the protected message and native model choice and makes
no routing request. Task names are not a substitute for readable assignments;
the pinned V2 runtime's protected messages remain ineligible for task-aware routing.

This launch uses Desktop's undocumented `CODEX_CLI_PATH` executable override and
requires a bundled runtime exposing native dynamic tools and
`turn/start.responsesapiClientMetadataPatch`. UG checks those runtime capabilities.
The override applies only to the launched app. Native utilities and exec-server
still run through the app's bundled executable; inference goes directly to the
configured gateway. No additional proxy, listener, or background service is added.
WSL Desktop overrides are unsupported. Builds that ignore `CODEX_CLI_PATH` cannot
offer these session commands; schema checks alone do not prove Desktop honors
the override. Native macOS and Windows UI validation remains required for each
pinned build. Project `.codex/config.toml` overrides and static
`responses_api_metadata.smart_router_state` settings must be removed before
using this integration, because UG cannot safely verify their attribution.
Adapter diagnostics stay in private `.ucode/codex-desktop/adapter-<pid>.log` files
under your home directory. UG retains at most 16 files with 64 fixed metadata
records each; these records exclude prompts, argument values and credentials.

When the workspace enables `smart_routing.enabled` for Codex, `ug configure` turns on
subagent routing for the direct Databricks gateway. An MDM deployment with
`ug configure --global` uses the managed Codex hook for every user on the machine.
Otherwise, after configuring Codex, opt in for the current workspace with
`ug chatgpt-desktop-smart-routing on`. Use `off` to remove a personal opt-in, or `status` to
check the workspace default. This workspace-wide `off` cannot remove a workspace
policy default; the per-chat off command above remains available. Restart Desktop
and start a new chat after changing these CLI defaults.

Without a managed hook, UG asks the local Codex app server to trust only UG's
`PreToolUse` command in `~/.codex/hooks.json`. Administrator restrictions still
apply. Reconfiguring after the workspace disables routing removes that hook unless
you opted in separately. Turning off or reverting removes UG's user hook and its native trust
record while preserving other hooks and trust decisions.

Desktop uses the Codex CLI router for plaintext subagent assignments that have
no explicit model. The parent model stays unchanged. If the router is unavailable,
Codex keeps its normal delegation behavior. Enabling routing also makes plaintext subagent tools
available in code mode for eligible v2 models through the generated catalog. The Desktop hook only
routes Desktop-originated sessions; Codex CLI sessions continue through their existing launch path.
Subscription relays, Model Provider Services and model locations are outside this Desktop flow.

### Codex desktop ChatGPT relay

When `ug configure` sets up Codex with a relayed OpenAI provider, it also points the Codex app's
`~/.codex/config.toml` at a loopback relay served by the same background service below (plain `codex`
then uses it too). Like Claude Desktop, `ug codex --provider` doesn't change the app. Restart the
app and sign in with ChatGPT. A provider you already set is left alone; `ug revert` removes ug's
entries.

### Codex desktop tracing

With workspace tracing enabled, run `ug configure --agents codex` on the machine
where Codex desktop's app server runs, then restart the app server once. This points
Codex's trace exporter in `~/.codex/config.toml` at the existing CLI OTEL proxy, served
by ug's per-user background service that starts at login; `ug codex` sessions keep their own proxy.
An exporter you already set is left alone. Disabling tracing or `ug revert` removes both. The
service runs once for every ug feature that needs it, on one loopback port, and stops when the
last one is removed; ug moves a `ug-codex-otel` service from an earlier version onto it.

| OS | Service | Diagnostics |
|----|---------|-------------|
| Linux | systemd user service `ug-background.service` | `journalctl --user -u ug-background.service` |
| macOS | LaunchAgent `com.databricks.ug-background` | `launchctl print gui/$(id -u)/com.databricks.ug-background` |
| Windows | Scheduled task `com.databricks.ug-background` | `schtasks /Query /TN com.databricks.ug-background /V /FO LIST` |

## Development

```bash
git clone https://github.com/databricks/unity-gateway
cd unity-gateway
uv sync
uv run pytest
uv run ruff check .
```

For integration tests against installed `ug` and agent versions, see
[tests/integration/README.md](tests/integration/README.md). The existing e2e
tests remain available separately:

```bash
UCODE_TEST_WORKSPACE=<db_workspace_url> uv run pytest tests/test_e2e.py -v
```

Known-flaky tests are quarantined from CI via a Lakebase table (skipped with a
`quarantined (flaky)` reason; the hourly schedule still runs them). To see or edit
the list by hand, query it directly and see
[docs/flaky-test-quarantine.md](docs/flaky-test-quarantine.md) for the quarantine
and un-quarantine upserts:

```bash
databricks psql --project ug-ci -- -c \
  "SELECT test_id, reason FROM quarantined_tests WHERE repo = 'databricks/unity-gateway' AND active;"
```

To add a new CLI agent, implement `src/ucode/agents/<name>.py`, register it in
`src/ucode/agents/__init__.py`, and add focused tests.
Desktop-app adapters live separately in `src/ucode/agents/desktop/`.
Desktop rendering consumes model IDs and headers from shared discovery/managed-config
parsing without revalidating or deduplicating them.
Claude Desktop profiles use Anthropic's [documented application-data locations](https://claude.com/docs/third-party/claude-desktop/data-storage#where-data-lives)
on macOS, Windows, and Linux, with no profile-directory override. Windows and Linux require the app to have been opened once;
their native GUI, credential-helper, and inference flows still need validation.
Profiles are named `Unity Gateway - <CLI profile name>` and use one reserved UUID:
`5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6`. Configure replaces that whole profile,
updates its metadata entry, and selects it. Switching workspaces replaces the same file.
Revert deletes that profile and entry, preserving unrelated profiles and metadata.
Only the previous selection is recorded in `~/.ucode/claude-desktop.json`;
no original profile contents are saved for revert. Old random-ID and workspace-derived
profiles are left untouched. A valid JSON `_comment` field warns against manual edits;
native Desktop acceptance of that field still needs a smoke test.
Workspace-specific UUID normalization is removed; existing CLI URL handling is unchanged.

Claude Desktop profile updates wait up to five seconds for the file lock across
platforms. A timeout leaves the operation holding the lock undisturbed. The Desktop
auth helper retains its existing shared deadline.

## Documentation

- [Databricks Unity Gateway overview](https://docs.databricks.com/aws/en/ai-gateway/overview-beta)
- [Databricks Unity Gateway coding agent integration](https://docs.databricks.com/aws/en/ai-gateway/coding-agent-integration-beta)
- [Databricks CLI authentication](https://docs.databricks.com/aws/en/dev-tools/cli/authentication)
- [Monitor Unity Gateway usage](https://docs.databricks.com/aws/en/ai-gateway/configure-ai-gateway-endpoints#track-usage-of-an-endpoint)

## Security

Please report security vulnerabilities to security@databricks.com rather than
opening a public issue.

## License

Licensed under the [Apache License, Version 2.0](./LICENSE). See [NOTICE.md](./NOTICE.md) for attribution.

## Publish skills from GitHub

Use the [Publish skills action](actions/publish-skills/README.md) to sync skill
folders in your GitHub repository to Unity Catalog on each push. No notebook, job,
or Unity Gateway CLI installation is required. After configuring Databricks
authentication and UC permissions, add this step to your workflow:

```yaml
- uses: databricks/unity-gateway/actions/publish-skills@main
  with:
    skills-directory: skills
    target-schema: acme.team_skills
```

The [setup guide](actions/publish-skills/README.md) includes complete OIDC and OAuth
workflows, custom folder mappings, sharing permissions, and verification steps.
Use `@main` for automatic updates or pin a reviewed commit for reproducible runs.

### Cloud Agents (preview)

Run `ug cloud` (Claude by default), `ug cloud claude` or `ug cloud codex` to run the agent in a new Databricks Sandbox while you use your local terminal. Requires Databricks CLI 1.29.0 or newer and OpenSSH; Linux and macOS only. Run `ug cloud resume` to choose a running or saved Claude Code or Codex session from any computer signed in to your Databricks workspace with your account; type part of its title to filter the list. When there is no running or saved session, bare `ug cloud resume` falls back to the latest local conversation. A saved session in a persistent Sandbox can restart it and reopen the conversation. Bookmarks are written when the session ID is known and at exit; new or changed titles appear after exit, and a crash or inactivity stop can lose the final update. Agent-generated titles can contain conversation text. Ask the agent to continue interrupted work. `ug cloud resume claude` or `ug cloud resume codex` skips the picker. See [commands, lifecycle and limits](docs/cloud.md).
