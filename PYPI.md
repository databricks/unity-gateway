# Unity Gateway

`ug` is the Unity Gateway CLI for managing and distributing governed coding agents across
an enterprise. It configures and launches coding agents — Codex, Claude Code, Gemini CLI,
OpenCode, Kilo, GitHub Copilot CLI, Pi, Google Antigravity CLI, and more — through Unity
Gateway in Databricks.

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
admin's settings or guided setup; `ug claude` and `ug codex` launch those agents in your
terminal through Unity Gateway in Databricks.
