# Codex Desktop subagent Smart Routing

Desktop routing is opt-in. One native `PreToolUse` hook selects models for readable
native v1/v2 child assignments through the existing UG router. It preserves the parent
model and original task text. Explicit child models, encrypted assignments, unsupported
sessions, and routing failures keep native behavior.

## Enable

Configure Codex for your chosen workspace/profile first, then run:

```bash
ug configure --agents codex --user
ug codex-desktop-smart-routing on
```

Approve only UG's `PreToolUse` handler in Desktop's hook settings. Quit and reopen
Desktop, select an available UG model, and start a fresh conversation. If Desktop
does not expose hook approval, launch its bundled Codex CLI, then type `/hooks`
interactively and trust only the UG handler. On macOS its usual path is:

```bash
"/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
```

`--user` is optional for the routing command; hooks are always user-only.
`--global` is rejected. Root `ug --dry-run ...` leaves routing unchanged.
Desktop chat `$smart-router` controls are not supported.

## Behavior and limits

Leave the child's model unspecified for selection. The hook rewrites the native
model field without a success banner or task prefix. Native nicknames stay native.
Model and rationale are recorded in the existing routing logs:

```bash
ug smart-router-logs --harness codex --session <session-id> --format table
ug codex-desktop-smart-routing status
ug codex-desktop-routing-diagnostics
```

The last command prints a bounded local trace of hook stages and fixed reason codes.
It excludes assignments, credentials, raw session IDs, and exception messages.
Status reports preference and exact hook presence, not native approval or completed
inference. Missing diagnostics do not prove the hook was never invoked.

Supported sessions use the configured Databricks gateway provider and a native
catalog. Candidates must match the configured workspace inventory, managed restrictions,
and exact native IDs, including canonical GPT aliases. Managed policies must list exact
model IDs; wildcard sources, provider/model-location sources, selected native profiles,
project `.codex/config.toml` overrides, subscription relays, and dynamic workspace
selectors are unsupported. Unsupported sessions fall back without routing.

Native 0.177.4 names the default v2 hook `collaborationspawn_agent`. The hook
honors the effective `features.multi_agent_v2.tool_namespace` and legacy spawn names;
it does not change native protocol or tool-mode choices. Encrypted direct calls
cannot be routed. CLI sessions bypass the Desktop hook.

## Configuration lifecycle

Opt-in installs one owned group in `CODEX_HOME/hooks.json` (default `~/.codex`) and
records ownership in `~/.ucode/codex-desktop-routing.json`. It prepares a UG-owned
catalog from configured candidates when needed. Bundled models supply metadata only.
Explicit `on` may replace a foreign user catalog reference, preserving the foreign
source and saving the original reference. Managed and system-only foreign references
remain authoritative.

UG-owned user catalogs enable collaboration in native code mode while preserving
model versions and tool modes. Ordinary user configure preserves that setting when
routing remains enabled; it does not recreate a catalog removed by normal configure.
Managed catalogs must enable code-mode collaboration themselves. Shared native catalog
changes can also affect bare `codex`.

```bash
ug codex-desktop-smart-routing off
```

Off removes only the unchanged owned handler and restores unchanged opt-in catalog
edits while workspace/policy ownership still matches. Edited hooks/files survive;
retained UG commands become inactive. Failed cleanup retains disabled restoration
data for retry. `ug revert` includes this cleanup. Ordinary configure takes ownership
of its resulting catalog and releases the earlier opt-in backup.

Workspace/provider changes, incompatible catalogs, or removed/edited hooks disable
an existing opt-in during user configure. Global configure leaves it alone. Re-run
`on` after correcting configuration. Restart Desktop and start a fresh conversation
after changed setup; threads predating opt-in cannot route.

## Verification

Ask a fresh parent to delegate a random file read without naming the child model,
wait for completion, and return its contents. Correlate the routing decision with
the completed child's native transcript model and confirm the parent stayed unchanged.
Repeat with an explicit child model and with routing off: neither should create a
routing decision. Actual native child-header rendering and GPT v2 routing still need
macOS/Windows validation; local component tests do not establish those outcomes.
