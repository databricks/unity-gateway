# Agent Config File Risks (Live-Session Breakage Reference)

Read this before adding, editing, or moving fields written by `ug configure` or `ug <agent>`.
Many files `ug` writes are watched, re-read, or concurrently modified by already-running coding
agent sessions. An edit that looks harmless on a fresh launch can break active chats, disconnect
MCP servers mid-turn, or lose user state.

## Files gated by `ug configure --gentle`

When `--gentle` is passed, `ug configure` checks whether these targets would change, skips writing
them, and warns only when pending changes exist (unchanged files stay silent, exit code remains `0`):

- **Codex**:
  - `requirements.toml` (`/etc/codex/requirements.toml`, `%ProgramData%\OpenAI\Codex\requirements.toml`)
  - `managed_config.toml` (`/etc/codex/managed_config.toml`, Linux/macOS)
  - In-place Codex binary upgrades/downgrades
- **Claude Code**:
  - `managed-settings.json` (`/etc/claude-code/`, `/Library/Application Support/ClaudeCode/`, `%ProgramFiles%\ClaudeCode\`)
  - `ucode-plugins/` (10 mod files beside `managed-settings.json`)
  - `~/.claude/settings.json`
  - `~/.claude.json`
  - `~/.claude/skills/`
  - In-place Claude binary upgrades/downgrades

## PR rules when touching agent files

1. **Never put volatile or version-stamped values in Codex `requirements.toml`'s provider block.**
   Codex 0.177+ compares the whole `[model_providers.<id>]` struct on every turn and blocks every
   open chat with `-32600 modelProviderPolicyConflict` if anything in it changes. Pass launch- or
   version-scoped headers via `env_http_headers` instead of static `http_headers`.
2. **Keep `--gentle` coverage up to date.** If you add a new writer, target path, or destructive
   cleanup for a **Hard break** or **Disruption / race** file below, gate it behind
   `managed_files.gentle_mode()` and `record_gentle_skip(...)` — and only warn when the file
   actually has pending changes.
3. **Preserve file-coupling invariants.** Never let a partial write or `--gentle` skip split coupled
   files:
   - Codex: `requirements.toml` and legacy `/etc/codex/managed_config.toml` removal (never remove
     the legacy lock if creating `requirements.toml` was skipped).
   - Codex: `/etc/codex/ug-model-catalog.json` must exist before `/etc/codex/config.toml` names it.
   - Claude Code: `managed-settings.json` and the 10 files under `ucode-plugins/` (settings enable
     those plugins).
   - Skills: `~/.claude/skills` and `~/.agents/skills` in `reconcile_managed_skills`
     (`existing_skill_on_disk` checks any root, so skipping only `.claude/skills` prevents later
     convergence).
4. **Avoid non-atomic writes (`write_json_file` / `write_toml_file`) on files an agent reads or
   writes live.** Both helpers truncate in place via `Path.write_text`. Use atomic temp-file +
   replace (`atomic_write_json` or `reconcile_privileged_files`) whenever concurrent readers exist,
   and remember an exclusive lock only coordinates `ug` processes unless the agent uses the same
   lock.
5. **Respect `--gentle` silence and exit code.** When on-disk content already matches desired
   content, emit no warning. Deferrals under `--gentle` keep exit code `0` so MDM and launcher
   scripts do not treat them as failures.

## Risk classifications

- **Hard break**: blocks turns, crashes active sessions, or fails open chats until restart.
- **Disruption / race**: hot-reloads live config (disconnecting/reconnecting MCPs or changing
  hooks/auth/permissions mid-turn), leaves transient missing files, or races the agent's own writes
  (lost updates).
- **Coupled**: must stay atomic with another gated file even if edits alone are lower risk.
- **Safe**: read at startup only, or ug-owned state not consumed by live agent turns.
- **Unverified**: primary docs/source do not establish live-session behavior; do not assume safe.

## File risk matrix

### Codex

| File | OS paths | Risk | What happens to running sessions | `--gentle` gated? |
|---|---|---|---|---|
| `requirements.toml` | Linux/macOS: `/etc/codex/requirements.toml`<br>Windows: `%ProgramData%\OpenAI\Codex\requirements.toml` | **Hard break** | Re-read on 13 app-server calls (`turn/start`, steer, compaction, review, sample, rejoin) across TUI, `codex exec`, external `codex app-server`, and Desktop. Changing `model_provider`, changing any field in `[model_providers.<active id>]`, creating a conflicting provider, or writing unparseable TOML fails open chats with `-32600 modelProviderPolicyConflict`. Other keys (`features`, `mcp_servers`, `allowed_*`, `hooks`, `otel`) apply only to future chats/reloads. | Yes (all paths: published `--global`, merge passthrough, Windows merge, relay withdrawal) |
| `managed_config.toml` | Linux/macOS: `/etc/codex/managed_config.toml` | **Hard break (malformed) / Coupled** | Re-read during live requirements checks (`load_managed_requirements_state`); refreshes legacy `approval_policy`, `approvals_reviewer`, and `sandbox_mode`, and unreadable/malformed TOML blocks turns. On published `--global`, removal of legacy `managed_config.toml` must stay coupled with `requirements.toml` creation. | Yes (coupled with `requirements.toml` on published `--global`; gated on merge & managed MCP) |
| System `config.toml` & user configs | `/etc/codex/config.toml`, `%ProgramData%\OpenAI\Codex\config.toml`, `~/.codex/config.toml`, `~/.codex/ucode.config.toml` | **Unverified** | Not re-read as managed provider requirements (retained provider route stays intact), but explicit config reload can refresh runtime config, hooks, plugins, and skills. | No |
| Model catalog JSON | `/etc/codex/ug-model-catalog.json`, `%ProgramData%\OpenAI\Codex\ug-model-catalog.json`, `~/.ucode/codex-model-catalog*.json` | **Safe (startup snapshot)** | Loaded at startup; deleting or corrupting a referenced file still breaks future launches or reloads. Keep companion ordering with `config.toml`. | No (except as companion of deferred `managed_config.toml`) |
| Codex binary upgrade/downgrade | `codex` / `codex.exe` (`codex update`, `npm install -g`) | **Disruption (Windows)** | Windows file locks during in-place upgrade can fail cleanup or leave the platform package missing for later launches. | Yes |

### Claude Code

| File | OS paths | Risk | What happens to running sessions | `--gentle` gated? |
|---|---|---|---|---|
| Machine `managed-settings.json` | Linux: `/etc/claude-code/managed-settings.json`<br>macOS: `/Library/Application Support/ClaudeCode/managed-settings.json`<br>Windows: `%ProgramFiles%\ClaudeCode\managed-settings.json` | **Disruption** | Watched and hot-reloaded live by running sessions: `managedMcpServers` changes reconnect and removals disconnect immediately in interactive sessions; permissions, settings hooks, `apiKeyHelper`, and additive `env` values apply live (while removed `env` keys stay set until restart, leaving split state). | Yes (published `--global`, merge, managed MCP, Auto cleanup) |
| Managed mod / plugin files (10 files) | Linux: `/etc/claude-code/ucode-plugins/...`<br>macOS: `/Library/Application Support/ClaudeCode/ucode-plugins/...`<br>Windows: `%ProgramFiles%\ClaudeCode\ucode-plugins\...` | **Coupled / Disruption** | Enabled by `managed-settings.json` (in-place directory marketplace). Updating files individually while reloading risks mixed-generation `.ts`/JSON loads, and updating without `managed-settings.json` (or vice versa) breaks enablement atomicity. | Yes (coupled atomically with `managed-settings.json`) |
| User `settings.json` | `~/.claude/settings.json` (honors `$CLAUDE_CONFIG_DIR`) | **Disruption / race** | Same live settings watcher as `managed-settings.json`, plus concurrent read-modify-write race with Claude's own writes (touched by `ug` during Auto cleanup). | Yes (per-user) |
| User state & MCP file | `~/.claude.json` (honors `$CLAUDE_CONFIG_DIR`) | **Disruption / race** | Claude Code reads and writes this file continuously during active sessions (auth, project state, caches, MCPs). `_update_claude_config` uses atomic replace and an exclusive **ug-only** lock, so a lost-update race with Claude remains. | Yes (per-user: user MCPs, `web_search` MCP, mods gate) |
| Claude skills directory | `~/.claude/skills/` | **Disruption** | Claude watches `SKILL.md` live (additions/removals apply to running sessions). `ug` removes the existing skill directory before copying the replacement, creating a transient missing-skill window. | Yes (per-user: bundled & managed skills) |
| Launch settings | `~/.claude/ucode-settings.json` | **Unverified** | Written only by `ug` and passed via `--settings` on `ug claude` launches; docs do not guarantee whether `--settings` paths are watched. | No |
| Claude binary upgrade/downgrade | `claude` / `claude.exe` (`claude upgrade`) | **Safe locally / Hard break on shared storage / Disruption on WinGet** | Native local updates stage in the background for next launch, but Anthropic warns running binaries read from disk and can bus-error on network/shared storage or in-place deletion, and WinGet upgrades can be blocked by a running binary on Windows. | Yes |

### Claude Desktop

| File | OS paths | Risk | What happens to running sessions | `--gentle` gated? |
|---|---|---|---|---|
| MDM policy, helpers, org plugin, 3P profile, Cowork marketplace | macOS: `/Library/Managed Preferences/com.anthropic.claudefordesktop.plist`, `/Library/Application Support/UnityGateway/claude-desktop-mdm/*`, `/Library/Application Support/Claude/org-plugins/ug`, `~/Library/Application Support/Claude-3p/...`<br>Windows: `HKLM\SOFTWARE\Policies\Claude`, `%ProgramFiles%\UnityGateway\claude-desktop-mdm\*`, `%ProgramFiles%\Claude\org-plugins\ug`, `%LOCALAPPDATA%\Claude-3p\...`<br>Linux: `~/.config/Claude-3p/...`<br>All: `~/.ucode/claude-{desktop,cowork,code-plugin}.json`, `~/.ucode/claude-{cowork,code}-marketplace/` | **Unverified** | Enterprise docs note specific keys (e.g., org login) require quit/reopen, not a blanket startup-only guarantee. Desktop's Code tab uses Claude Code's `managed-settings.json` (which is gated above). | No |

### Other per-user agents & shared files

| Agent | File(s) | Risk | Notes for PR authors | `--gentle` gated? |
|---|---|---|---|---|
| **GitHub Copilot** | `/etc/github-copilot/managed-settings.json` (+ macOS/Windows) | **Safe** | GitHub docs confirm file-based managed settings load on restart (unlike cloud/MDM policies). | No |
| **GitHub Copilot CLI** | `~/.copilot/mcp-config.json`, `~/.copilot/settings.json` | **Disruption / race** | Non-atomic `write_json_file` RMW race with Copilot CLI writes; `~/.copilot/ucode.env` is Unverified. | No |
| **VS Code** | User `settings.json`, extension updates (`code --install-extension`) | **Disruption / race** | `User/settings.json` is live-applied and written by VS Code without a shared lock; extension updates can prompt an extension-host restart. | No |
| **Cursor** | `~/.cursor/mcp.json` | **Disruption / race** | Cursor reloads MCP clients / tool lists when entries change, and `ug` writes it with non-atomic `write_json_file`. | No |
| **Gemini CLI** | `~/.ucode/.gemini-home/.gemini/settings.json` | **Disruption / race** | Non-atomic `write_json_file` RMW race (`~/.gemini/ucode.env` is Unverified). | No |
| **Pi** | `~/.ucode/pi-home/.pi/agent/{models.json,settings.json}` | **Disruption / race** | `models.json` reloads on `/model` while `ug` writes non-atomically; `settings.json` has an RMW race. | No |
| **OpenCode / Kilo / Antigravity / Genie** | Agent-specific user configs & plugins (`~/.ucode/genie-setup.json` is **Safe**) | **Unverified** | OpenCode docs mention watched config dirs; Kilo `/reload` refuses during active sessions; Antigravity re-reads skills per turn. Do not assume live edits are risk-free. | No |
| **Unity Gateway state** | `/etc/unitygateway/{managed-settings.json,agents-state.json}`, `~/.ucode/{state.json,managed-config.json,refresh_ts.json,managed-backups/*}` | **Safe** | Owned by `ug`; not read by live agent turns. Keep `agents-state.json` accurate when `--gentle` skips creates or removals so `ug revert` and later runs converge. | No |
