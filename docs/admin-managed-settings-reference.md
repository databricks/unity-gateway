# Admin-managed agent settings reference

A managed run is `ug configure --global` on a workspace that publishes an agent configuration. It
rebuilds each supported agent's machine-wide files from that configuration. It runs as root on
Linux and macOS, or as Administrator/SYSTEM on Windows, often from an MDM policy, a provisioning
script, or a fleet tool. This page lists the files, fields, exit codes, report outcomes, and keys
that Unity Gateway owns. For why it works this way, see
[About admin-managed agent settings](admin-managed-settings-explained.md).

The supported agents are Claude Code, Codex, Kilo Code, OpenCode and GitHub Copilot.

`ug configure` (without `--global`) also applies agent native settings pass-through
(`agent_native_config`), requesting sudo on Linux/macOS or administrator rights on Windows when
updating machine-wide files. It merges into existing settings, tracks the values it owns for
removal and `ug revert`, and on Windows delivers Codex's `config` defaults into
`~/.codex/config.toml` while preserving user-configured keys. For Claude Code,
`agent_native_config.claude_code.managed_settings` takes over completely when set and ignores
legacy `agent_native_settings`. `--global` continues to rebuild the complete managed files and
leaves a marker that makes subsequent runs without `--global` leave those files unchanged.

## Files

| Agent | File | Developers can override |
| --- | --- | --- |
| Claude Code | `/Library/Application Support/ClaudeCode/managed-settings.json` on macOS, `/etc/claude-code/managed-settings.json` on Linux, `C:\Program Files\ClaudeCode\managed-settings.json` on Windows | No |
| Codex | `/etc/codex/requirements.toml` on Linux and macOS, `C:\ProgramData\OpenAI\Codex\requirements.toml` on Windows | No |
| Codex | `/etc/codex/config.toml` on Linux and macOS, `C:\ProgramData\OpenAI\Codex\config.toml` on Windows | Yes |
| Codex | `/etc/codex/ug-model-catalog.json` on Linux and macOS, `C:\ProgramData\OpenAI\Codex\ug-model-catalog.json` on Windows (only for a static model list, named by `config.toml`) | Yes |
| GitHub Copilot | `/etc/github-copilot/managed-settings.json` on Linux, `/Library/Application Support/GitHubCopilot/managed-settings.json` on macOS, `C:\Program Files\GitHubCopilot\managed-settings.json` on Windows (only when `github_copilot.managed_settings` sets a key) | No |
| Unity Gateway | `/etc/unitygateway/managed-settings.json` on Linux and macOS, `C:\ProgramData\UnityGateway\managed-settings.json` on Windows: the saved agent configuration | — |
| Unity Gateway | `/etc/unitygateway/agents-state.json` on Linux and macOS, `C:\ProgramData\UnityGateway\agents-state.json` on Windows: the marker file | — |
| Unity Gateway | The recipe mod's files, in the `ucode-plugins` folder beside the Claude Code managed file: it writes the smart-router recipe to `CLAUDE_CODE_EXTRA_BODY` and tags ug's `User-Agent` in `ANTHROPIC_CUSTOM_HEADERS` with Claude's entrypoint | — |

The run builds each agent file from these layers. A later layer replaces an earlier one:

| File | Layers, lowest first |
| --- | --- |
| `managed-settings.json` | Unity Gateway defaults, `agent_native_settings` and `claude_code.managed_settings`, feature settings, gateway settings |
| `requirements.toml` | `codex.requirements`, the gateway provider |
| `config.toml` | `codex.config`, `model` from `default_models.default_model`, `mcp_servers`, `model_catalog_json` naming `ug-model-catalog.json` |

While the marker file exists, no other `ug` run writes these files, and other runs read the saved
agent configuration instead of fetching it.

## Unity Gateway fields

| Field | Claude Code | Codex |
| --- | --- | --- |
| `default_models` | Each family pin becomes `env.ANTHROPIC_DEFAULT_<FAMILY>_MODEL` | `default_model` becomes `model` in `config.toml` |
| `models.sources`, `models.model_services` | Becomes `modelPicker` (`availableModels` and `enforceAvailableModels` are not set by default and may be set via native settings). A family with no pin gets the newest model of that family in the list | Becomes `ug-model-catalog.json`, which `config.toml` names as the machine-wide default; developers can override it with `~/.codex/config.toml` or `-c model_catalog_json=...` |
| `models.unity_catalog_location` | Adds the `Databricks-Model-Service-Parent-Schema` header. Models are resolved per developer by `ug claude` | Resolved per developer by `ug codex` |
| `models.model_provider_service` | Adds the `Databricks-Model-Provider-Service` header. Family pins become `env.ANTHROPIC_DEFAULT_<FAMILY>_MODEL` | Resolved per developer by `ug codex` |
| `http_headers` | Added to `env.ANTHROPIC_CUSTOM_HEADERS` | Added to the provider's `http_headers` |
| `tracing` | Seven OTEL `env` keys and `otelHeadersHelper` | Set per launch by `ug codex` |
| `smart_routing` | The model is chosen per launch by `ug claude` | The model is chosen per launch by `ug codex` |
| `mcp_servers` | `managedMcpServers` | `mcp_servers` in `config.toml`. Added to an allowlist that `codex.requirements` sets |

## Native fields

| Field | Agent | Written to | Developers can override |
| --- | --- | --- | --- |
| `agent_native_settings` | Claude Code | `managed-settings.json` | No |
| `agent_native_config.claude_code.managed_settings` | Claude Code | `managed-settings.json` | No |
| `agent_native_config.codex.config` | Codex | `config.toml` | Yes |
| `agent_native_config.codex.requirements` | Codex | `requirements.toml` | No |
| `agent_native_config.github_copilot.managed_settings` | GitHub Copilot | GitHub Copilot's `managed-settings.json` | No, except entries of `enabledPlugins` and `extraKnownMarketplaces`, which Copilot merges with the developer's |

Each agent's `config` takes one `agent_native_config` object, which sets one variant named for
the agent, such as `claude_code` or `codex`. This page shortens the paths, for example to
`codex.requirements`. For example:

```json
{
  "agent": "CODING_AGENT_CODEX",
  "config": {
    "agent_native_config": {
      "codex": {
        "requirements": {"allowed_sandbox_modes": ["read-only", "workspace-write"]},
        "config": {"approval_policy": "on-request"}
      }
    }
  }
}
```

The server doesn't check what the native fields contain: `ug` decides what is written, from the
ownership tables below. When a Claude Code entry sets
`agent_native_config.claude_code.managed_settings`, it takes over completely and legacy
`agent_native_settings` is ignored.

Each field is a JSON object. Codex fields have the same structure as the TOML file. Values are
written as given, including `null` for Claude Code. Codex drops `null` values, because TOML has no
`null`, and the run report lists each dropped key.

### GitHub Copilot

`github_copilot.managed_settings` is written into GitHub Copilot's machine-wide
`managed-settings.json`, which Copilot CLI and the GitHub Copilot app read as policy. Unity Gateway
writes no model or gateway key there: developers reach the gateway through `ug copilot`, and a
managed `model` would lock every developer's model picker, so set `model` only to lock it.

Copilot's custom agents (subagents) come from plugins. Register your marketplace with
`extraKnownMarketplaces` and require its plugin with `enabledPlugins`:

```json
"agent_native_config": {
  "github_copilot": {
    "managed_settings": {
      "extraKnownMarketplaces": {
        "corp": {"source": {"source": "directory", "path": "/opt/corp/copilot-marketplace"}}
      },
      "enabledPlugins": {"reviewers@corp": true}
    }
  }
}
```

Copilot CLI loads plugins from a managed marketplace from version 1.0.110 on; earlier versions
register the marketplace but don't load its plugins. A plugin's agent is named
`<plugin>:<agent>`, for example `copilot --agent reviewers:code-reviewer`.

A managed run rebuilds the file from these keys. Without `--global`, `ug configure` merges them
into the file as it does the other agents' native settings: it keeps keys it didn't write, such as
the `copilotInferenceUrl` of Unity Gateway's seat relay, and removes the ones you drop. `--user`
skips them. The `seat_relay` feature below is on while GitHub Copilot's `models.model_provider_service`
relays each developer's GitHub Copilot seat. `managed_settings_json` (a workspace file) isn't read
yet, as for the other agents.

## Command

```bash
ug configure --global --workspace https://<workspace> [--agents claude,codex] [--principal <user> | --group <g1,g2>] [--dry-run] [--from-file draft.json] [--preserve-sessions]
```

| Option | Effect |
| --- | --- |
| `--workspace` | The workspace. `UG_WORKSPACE`, `--profile`, or the marker file can supply it instead |
| `--agents` | The agents to rebuild. The default is every supported agent. Other agents are skipped. When the workspace differs from the last run's, every supported agent is rebuilt |
| `--principal` | With `--global`, resolve the configuration with the overrides that match this user email or username; the user's groups are resolved server-side |
| `--group` | With `--global`, resolve the configuration with the overrides that match a comma-separated list of group names. Cannot be combined with `--principal` |
| `--dry-run` | Lists each file the run would create, replace, or remove, prints the new contents and the report, and writes nothing |
| `--from-file` | With `--dry-run`, reads a draft agent configuration in the format that `ug export` writes |
| `--preserve-sessions` | Skips writing files that break or disrupt running agent sessions (Codex `requirements.toml` and legacy `managed_config.toml`; Claude Code `managed-settings.json` and `ucode-plugins/`), exiting 0 and warning only when pending changes were not written |

`--principal` and `--group` require `--global` (they resolve the machine-wide policy for another
principal), so they exit 2 with `--user` or a bare `ug configure`.

All matching overrides compose onto the base configuration in top-down priority order, with earlier
entries winning conflicts. Without `--principal` or `--group`, `ug configure` — including `--user`,
`UG_SKIP_OS_SETTINGS=1`, an OS without machine policy, and `--global` (with or without `--mdm`) —
resolves the signed-in caller's overrides (`UserContext`) and falls back to the base configuration
on any resolution error. `--principal` and `--group` fail with a nonzero exit, instead of falling
back, when overrides are turned off for the workspace, the gateway doesn't support them, or the
read is refused. Both exit 2 together, and with `--from-file`. The `overrides` themselves are never
written to the machine-wide or per-user settings files.

These options exit 2 in a managed run: `--use-pat`,
`--client-id`, `--mcp`, `--provider`, `--model-location`, `--enable-databricks-ai-tools`, and
`--enable-server-side-web-search`.

On a machine without the marker file, `--global` merges its settings into the existing
machine-wide files when the workspace publishes no agent configuration.

## Exit codes

| Exit | Meaning | Files |
| --- | --- | --- |
| 0 | Written, already current, or removed | Updated |
| 2 | Usage or setup error, such as a `ug` installation that other users can't run | Unchanged |
| 3 | Not root, `sudo -n` fails, and no terminal can approve a sudo prompt (or not elevated on Windows) | Unchanged |
| 4 | The agent configuration or its MCP servers couldn't be read, including an unsupported `spec_version`. Before the first managed run, a transient read failure warns and merges instead; an unsupported spec fails | Unchanged |
| 5 | No agent configuration is published, or coding agent configs are off, on a machine with the marker file | Unchanged |
| 6 | A write failed, or another process changed a file during the write | Each file is replaced atomically. After a failed write, the run restores every file it changed. A file that another process changed is left as that process wrote it |

## Run report outcomes

| Outcome | Meaning |
| --- | --- |
| `[applied]` | The key was written as set |
| `[skipped]` | Unity Gateway owns the key, so the value was dropped. The note gives the reason |
| `[overrode Unity Gateway default]` | The value replaced a Unity Gateway default |
| `dropped` | The agent isn't in `enabled_agents`, so its files were deleted |

## Developer commands after a published agent configuration is used

| Command | Result |
| --- | --- |
| `ug claude` or `ug codex`, first run | Signs in to Databricks and writes the developer's own settings. Prints "This machine's machine-wide settings come from your workspace's published agent configuration." |
| `ug claude` or `ug codex`, later runs | Launches without checking the machine-wide files |
| `ug configure` | Updates the developer's own settings |
| `ug status` | Shows `Machine-wide settings: From the published agent configuration` |
| `ug --header` or `UG_HEADERS` | Not sent. The launch warns, because a managed run doesn't support per-launch headers. Add them to the agent configuration's `http_headers` instead |
| `ug revert` | Reverts the developer's own settings and leaves the machine-wide files |
| `ug revert` as root (Linux/macOS) or Administrator (Windows) | Deletes the machine-wide files, the saved agent configuration, and the marker file. It then removes what an earlier `ug configure --global` without a published agent configuration left, such as the header mod |
| `claude` or `codex` | Uses the gateway, the sign-in, and the native fields, after one `ug claude` or `ug codex` run. Discovered models, tracing, and smart routing need `ug` |

Codex reads its files when it starts. Claude Code rereads `managed-settings.json` during a session,
except keys that it reads only at startup, such as `model`.

## Key classes

| Class | Your value | Unity Gateway's value |
| --- | --- | --- |
| Reserved | Dropped, and listed as `[skipped]` | Written when **Written by Unity Gateway** is Yes |
| Reserved while a feature is on | Dropped while the feature is on. Written while it is off | Written while the feature is on |
| Unity Gateway default | Written, and listed as `[overrode Unity Gateway default]` | Written when you don't set the key |
| Shared list | Kept | Added to your entries |
| Shared table | Kept, except entries with a name that Unity Gateway registers | Added to your entries |

**Written by Unity Gateway: No** marks a key that Unity Gateway never writes into the file but
still drops from your settings, so that a value set per launch or per developer takes effect.

A value that replaces a whole object counts as a value for every listed key inside it. For example,
`"env": null` is dropped, because it would remove the gateway keys.

For a published global Codex configuration, `allow_managed_hooks_only` and
`features.hooks` are retained as published. When the workspace enables smart routing for Codex,
UG adds its fixed routing hooks to the published
`hooks` entries; a disabled hooks policy remains authoritative. Other configure modes follow the
table below.

When the workspace enables Codex smart routing, a routed session can select its own preset or
pass `--enable-smart-routing` and use the published hooks. For example, Isaac's
`SMART_ROUTER_CONFIG_VERSION` still determines which prompts get routed. If the hooks are
missing, UG uses launch-time hooks. If an installed hook fails validation, UG warns and starts
Codex with routing off.

When `DATABRICKS_BEARER_COMMAND` supplies the session token, `ug codex` uses launch-time
routing hooks so the command can refresh the token. These require policy to allow launch-time
hooks, and Codex may prompt for approval.

Bare `ug configure` can also register these hooks when run as administrator with a protected shared
UG runtime. For Desktop, when no managed hook is available and policy allows user hooks,
UG registers its own spawn command in `hooks.json` and asks Codex to trust that exact handler.
An unprivileged CLI launch still uses Codex's normal hook approval flow.
An unprivileged configure also skips workspace-supplied native hook commands; an administrator
must run configure to install those as machine policy.
For a published global configuration containing Codex routing or native hooks, run
`ug configure --global` as administrator, even when passwordless sudo is available.

Keys that the tables don't list are written as given. Later `ug` releases can reserve more keys.
Check the tables for the `ug` version that your fleet runs.

<!-- BEGIN GENERATED OWNERSHIP TABLES: run `uv run python -m ucode.ownership --write docs/admin-managed-settings-reference.md` -->

### Claude Code: `claude_code.managed_settings`

| Key | Class | Feature | Written by Unity Gateway | Value | Note |
| --- | --- | --- | --- | --- | --- |
| `apiKeyHelper` | Reserved |  | Yes |  | Runs `ug auth-token` for Databricks sign-in; omitted for a Claude subscription relay. |
| `env.ANTHROPIC_BASE_URL` | Reserved |  | Yes |  | The AI Gateway endpoint, or the fixed loopback endpoint shared by overlapping managed `ug claude` subscription sessions. The on-demand helper stops after the last launcher disconnects. |
| `env.ANTHROPIC_CUSTOM_HEADERS` | Reserved |  | Yes |  | Use `http_headers` in the agent configuration. |
| `env.CLAUDE_CODE_USE_GATEWAY` | Reserved |  | Yes |  | Routes Claude Code through the gateway. |
| `env.CLAUDE_CODE_API_KEY_HELPER_TTL_MS` | Reserved |  | Yes |  | It matches the token lifetime. |
| `env.ANTHROPIC_AUTH_TOKEN` | Reserved |  | Yes |  | Unity Gateway writes it blank, so a credential in the shell can't replace the gateway sign-in. |
| `env.ANTHROPIC_API_KEY` | Reserved |  | Yes |  | Unity Gateway writes it blank, so a credential in the shell can't replace the gateway sign-in. |
| `env.CLAUDE_CODE_USE_BEDROCK` | Reserved |  | Yes |  | Unity Gateway writes it blank, so developers can't bypass the gateway. |
| `env.CLAUDE_CODE_USE_VERTEX` | Reserved |  | Yes |  | Unity Gateway writes it blank, so developers can't bypass the gateway. |
| `env.CLAUDE_CODE_USE_FOUNDRY` | Reserved |  | Yes |  | Unity Gateway writes it blank, so developers can't bypass the gateway. |
| `env.CLAUDE_CODE_USE_ANTHROPIC_AWS` | Reserved |  | Yes |  | Unity Gateway writes it blank, so developers can't bypass the gateway. |
| `env.CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD` | Reserved |  | Yes |  | Unity Gateway writes it blank, so developers can't bypass the gateway. |
| `env.CLAUDE_CODE_USE_MANTLE` | Reserved |  | Yes |  | Unity Gateway writes it blank, so developers can't bypass the gateway. |
| `awsAuthRefresh` | Reserved |  | No |  | It has no effect while `env.CLAUDE_CODE_USE_BEDROCK` is blank. |
| `awsCredentialExport` | Reserved |  | No |  | It has no effect while `env.CLAUDE_CODE_USE_BEDROCK` is blank. |
| `gcpAuthRefresh` | Reserved |  | No |  | It has no effect while `env.CLAUDE_CODE_USE_VERTEX` is blank. |
| `forceLoginMethod` | Reserved |  | No |  | The gateway handles sign-in. |
| `env.ANTHROPIC_DEFAULT_FABLE_MODEL` | Reserved |  | Yes |  | Use `default_models`. Unity Gateway writes it when the agent configuration pins the family. |
| `env.ANTHROPIC_DEFAULT_OPUS_MODEL` | Reserved |  | Yes |  | Use `default_models`. Unity Gateway writes it when the agent configuration pins the family. |
| `env.ANTHROPIC_DEFAULT_SONNET_MODEL` | Reserved |  | Yes |  | Use `default_models`. Unity Gateway writes it when the agent configuration pins the family. |
| `env.ANTHROPIC_DEFAULT_HAIKU_MODEL` | Reserved |  | Yes |  | Use `default_models`. Unity Gateway writes it when the agent configuration pins the family. |
| `env.ANTHROPIC_DEFAULT_FABLE_MODEL_NAME` | Reserved |  | No |  | The model picker shows the routable model ID. |
| `env.ANTHROPIC_DEFAULT_OPUS_MODEL_NAME` | Reserved |  | No |  | The model picker shows the routable model ID. |
| `env.ANTHROPIC_DEFAULT_SONNET_MODEL_NAME` | Reserved |  | No |  | The model picker shows the routable model ID. |
| `env.ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME` | Reserved |  | No |  | The model picker shows the routable model ID. |
| `env.CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS` | Reserved |  | No |  | It would turn off 1-hour prompt caching. |
| `env.CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY` | Reserved |  | No |  | `ug claude` sets it per launch when the developer opts in. |
| `env.ANTHROPIC_MODEL` | Reserved while a feature is on | `smart_routing` | No |  | `ug claude` sets it per launch while smart routing is on. |
| `modelPicker` | Reserved while a feature is on | `models` | Yes |  | Use `models`. Unity Gateway writes it when `models.sources` or `models.model_services` lists the models. |
| `env.CLAUDE_CODE_ENABLE_TELEMETRY` | Reserved while a feature is on | `tracing` | Yes |  | Unity Gateway tracing and your own OTEL export can't run together. |
| `env.CLAUDE_CODE_ENHANCED_TELEMETRY_BETA` | Reserved while a feature is on | `tracing` | Yes |  | Unity Gateway tracing and your own OTEL export can't run together. |
| `env.OTEL_TRACES_EXPORTER` | Reserved while a feature is on | `tracing` | Yes |  | Unity Gateway tracing and your own OTEL export can't run together. |
| `env.OTEL_EXPORTER_OTLP_TRACES_PROTOCOL` | Reserved while a feature is on | `tracing` | Yes |  | Unity Gateway tracing and your own OTEL export can't run together. |
| `env.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | Reserved while a feature is on | `tracing` | Yes |  | Unity Gateway tracing and your own OTEL export can't run together. |
| `env.CLAUDE_CODE_OTEL_HEADERS_HELPER_DEBOUNCE_MS` | Reserved while a feature is on | `tracing` | Yes |  | Unity Gateway tracing and your own OTEL export can't run together. |
| `env.CLAUDE_CODE_PROPAGATE_TRACEPARENT` | Reserved while a feature is on | `tracing` | Yes |  | Unity Gateway tracing and your own OTEL export can't run together. |
| `otelHeadersHelper` | Reserved while a feature is on | `tracing` | Yes |  | Claude Code applies this helper to every OTEL signal, so your exporters would get Unity Gateway's headers. |
| `managedMcpServers` | Reserved |  | Yes |  | Unity Gateway writes the Databricks MCP servers from `mcp_servers` in the agent configuration. |
| `allowedMcpServers` | Shared list |  | Yes |  | When you set an allowlist, Unity Gateway adds its MCP servers to it. |
| `env.ENABLE_PROMPT_CACHING_1H` | Unity Gateway default |  | Yes | `"1"` | 1-hour prompt caching. |
| `env.ENABLE_TOOL_SEARCH` | Unity Gateway default |  | Yes | `"true"` | Loads MCP tools on demand. |
| `permissions.deny` | Shared list |  | Yes |  | Unity Gateway adds `WebSearch`, because the gateway rejects Claude's hosted web search. |
| `extraKnownMarketplaces.ucode-managed` | Reserved |  | Yes |  | Unity Gateway's managed marketplace: the directory its recipe mod loads from. |
| `enabledPlugins.ug-smart-router-recipe@ucode-managed` | Reserved |  | Yes |  | Unity Gateway's recipe mod, which writes the smart-router recipe from the policy tier. |
| `prependPlugins` | Shared list |  | Yes |  | Unity Gateway keeps the built-in guard; configure prepends its header mod. |
| `appendPlugins` | Shared list |  | Yes |  | Unity Gateway appends its recipe mod so it sees model changes made by user mods. |

### Codex: `codex.requirements`

| Key | Class | Feature | Written by Unity Gateway | Value | Note |
| --- | --- | --- | --- | --- | --- |
| `model_provider` | Reserved |  | Yes |  | Unity Gateway locks the provider to the gateway. |
| `model_providers` | Reserved |  | Yes |  | Unity Gateway defines the gateway provider. |
| `model_catalog_json` | Reserved |  | No |  | Use `models.sources`. Unity Gateway names its model catalog in config.toml. |
| `models.new_thread` | Reserved |  | No |  | The default model comes from `default_models.default_model`. |
| `config_server` | Reserved |  | No |  | It would let another server outrank Unity Gateway's requirements. |
| `otel.trace_exporter` | Reserved while a feature is on | `tracing` | No |  | It would replace the exporter `ug codex` points at its tracing proxy. |
| `allow_managed_hooks_only` | Reserved while a feature is on | `smart_routing` | No |  | Published global policy retains this value; elevated ordinary configure retains it when managed routing is enabled. |
| `features.hooks` | Reserved while a feature is on | `smart_routing` | No |  | Published global policy retains this value; elevated ordinary configure retains it when managed routing is enabled. |
| `mcp_servers` | Shared table |  | Yes |  | When you set an allowlist, Unity Gateway adds its MCP servers to it. |

### Codex: `codex.config`

| Key | Class | Feature | Written by Unity Gateway | Value | Note |
| --- | --- | --- | --- | --- | --- |
| `model_provider` | Reserved |  | No |  | Unity Gateway sets it in requirements.toml, so a value here has no effect. |
| `model_providers.Databricks` | Reserved |  | No |  | Unity Gateway sets it in requirements.toml, so a value here has no effect. For a model list containing subscription relay destinations, configure can relax unchanged provider-selection locks ug introduced before the user signs in, retaining gateway authentication, unrelated settings and independently managed policy. |
| `model` | Reserved |  | Yes |  | The default model comes from `default_models.default_model`. |
| `model_catalog_json` | Reserved |  | Yes |  | Use `models.sources`. Unity Gateway names its model catalog here when the workspace curates models; a developer's own `model_catalog_json` overrides it. |
| `mcp_servers` | Shared table |  | Yes |  | Unity Gateway writes the Databricks MCP servers from `mcp_servers` in the agent configuration. Your entries with the same names are dropped. |
| `hooks.state` | Reserved while a feature is on | `smart_routing` | No |  | Native hook trust is scoped to a handler hash; UG removes only its own Desktop handler record and re-keys later PreToolUse handler records whose position shifts. |

### Kilo Code: `kilo.managed_config`

| Key | Class | Feature | Written by Unity Gateway | Value | Note |
| --- | --- | --- | --- | --- | --- |
| `model` | Reserved |  | Yes |  | Use `default_models` in the agent configuration. |
| `provider.databricks-anthropic` | Reserved |  | Yes |  | The AI Gateway provider for Claude models. Unity Gateway writes only its `whitelist`, from the managed model list. |
| `provider.databricks-google` | Reserved |  | Yes |  | The AI Gateway provider for Gemini models. Unity Gateway writes only its `whitelist`, from the managed model list. |
| `provider.databricks-oss` | Reserved |  | Yes |  | The AI Gateway provider for open-weight models. Unity Gateway writes only its `whitelist`, from the managed model list. |
| `provider.databricks-openai` | Reserved |  | Yes |  | The AI Gateway provider for GPT models. Unity Gateway writes only its `whitelist`, from the managed model list. |

### OpenCode: `opencode.managed_config`

| Key | Class | Feature | Written by Unity Gateway | Value | Note |
| --- | --- | --- | --- | --- | --- |
| `model` | Reserved |  | Yes |  | Use `default_models` in the agent configuration. |
| `provider.databricks-anthropic` | Reserved |  | Yes |  | The AI Gateway provider for Claude models. Unity Gateway writes only its `whitelist`, from the managed model list. |
| `provider.databricks-google` | Reserved |  | Yes |  | The AI Gateway provider for Gemini models. Unity Gateway writes only its `whitelist`, from the managed model list. |
| `provider.databricks-oss` | Reserved |  | Yes |  | The AI Gateway provider for open-weight models. Unity Gateway writes only its `whitelist`, from the managed model list. |
| `provider.databricks-openai` | Reserved |  | Yes |  | The AI Gateway provider for GPT models. Unity Gateway writes only its `whitelist`, from the managed model list. |
| `providers.databricks-anthropic` | Reserved |  | No |  | OpenCode v2 plural key for the AI Gateway provider for Claude models. |
| `providers.databricks-google` | Reserved |  | No |  | OpenCode v2 plural key for the AI Gateway provider for Gemini models. |
| `providers.databricks-oss` | Reserved |  | No |  | OpenCode v2 plural key for the AI Gateway provider for open-weight models. |
| `providers.databricks-openai` | Reserved |  | No |  | OpenCode v2 plural key for the AI Gateway provider for GPT models. |

### GitHub Copilot: `github_copilot.managed_settings`

| Key | Class | Feature | Written by Unity Gateway | Value | Note |
| --- | --- | --- | --- | --- | --- |
| `copilotInferenceUrl` | Reserved while a feature is on | `seat_relay` | No |  | While GitHub Copilot's provider service relays each developer's GitHub Copilot seat, Copilot's own model turns must reach Unity Gateway's seat relay, and another URL would send them past the gateway. The relay runs for each developer, so the machine-wide file doesn't name it. |
| `copilotInferenceAuthProvider` | Reserved while a feature is on | `seat_relay` | No |  | It would replace the GitHub token Unity Gateway's seat relay needs. |
| `allowedMcpServers` | Shared list |  | Yes |  | When you set an allowlist, Unity Gateway adds the MCP servers it registers for GitHub Copilot, as `serverName` entries. |

<!-- END GENERATED OWNERSHIP TABLES -->
