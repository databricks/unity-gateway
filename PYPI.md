# Unity Gateway

`ug` is the Unity Gateway CLI for managing and distributing governed coding agents across
an enterprise. It configures and launches coding agents — Codex, Claude Code, Gemini CLI,
OpenCode, Kilo, GitHub Copilot CLI, Pi, and Google Antigravity CLI — through AI Gateway,
and can register Databricks MCP servers for Cursor Agent.

## Requirements

- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/)
- `npm`, when an agent CLI needs automatic installation

## Install

```bash
uv tool install unity-gateway
ug --version
```

## Quick start

```bash
ug configure
ug claude
ug codex
```

`ug configure` signs in to a Databricks workspace and configures your agents using your
admin's settings or guided setup; `ug claude` and `ug codex` launch those agents through
AI Gateway in your terminal.

## Links

- Full README: <https://github.com/databricks/unity-gateway/blob/main/README.md>
- Documentation: <https://docs.databricks.com/aws/en/ai-gateway/coding-agent-ug-cli>
- Issues: <https://github.com/databricks/unity-gateway/issues>
- Releases: <https://github.com/databricks/unity-gateway/releases>
