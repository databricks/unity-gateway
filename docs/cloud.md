# Cloud Agents in Databricks Sandbox (preview)

> **Experimental.** `ug cloud` is a work in progress: commands, flags and behaviour can change or
> break without notice. Every `ug cloud` command prints this warning on stderr.

`ug cloud` runs the whole Claude or Codex process in a Databricks Sandbox while you use your
local terminal. It uses your configured ug workspace, or an explicit `--profile` or `--workspace`
before the agent name. Local files and credentials are not uploaded.

Requirements: Linux or macOS, OpenSSH, Databricks CLI 1.29.0 or newer, and a Sandbox image that
provides `ug` and the agent on its PATH with the Sandbox's service-mounted Databricks credential.
Windows and shared-host workspace selection are not supported yet.

## Command boundary

Options before the agent name belong to ug. Everything after the agent name, or after `--`, goes
to the agent unchanged. Two flags therefore mean different things by position:

- `--profile` before `claude` or `codex` selects the Databricks profile. After the agent name it
  is the agent's own profile option.
- `--resume` before the agent name is deprecated; use `ug cloud resume`. After the agent name it is
  always the agent's native resume option.

`ug cloud` alone, with or without `--profile`, `--workspace`, `--id` or `--directory`, starts the
default agent exactly like `ug cloud claude` with no agent arguments. Agent arguments need the
agent name: `ug cloud -p "task"` is rejected, so write `ug cloud claude -p "task"`. Without a
terminal, `ug cloud` prints its help and creates nothing.

`--` ends ug cloud's options and everything after it goes to the Sandbox's `ug claude` or `ug codex`, so
`ug cloud claude -- --help` prints that ug command's help, not the agent's own.

## Commands

| Command | Behavior |
|---|---|
| `ug cloud` | Start a new Claude conversation, like `ug cloud claude`; a saved workspace agent configuration whose default agent is Codex starts Codex instead. Needs a terminal |
| `ug cloud claude` | Start a new Claude conversation in a new Sandbox; no session picker |
| `ug cloud codex` | Start a new Codex conversation in a new Sandbox; no session picker |
| `ug cloud resume claude` | Resume the last Claude conversation in its retained Sandbox |
| `ug cloud resume codex` | Resume the latest Codex conversation in the last retained Sandbox |
| `ug cloud resume` | Resume whichever agent you opened most recently here |
| `ug cloud --id ID claude` | Start a new Claude conversation in an existing Sandbox |
| `ug cloud claude -p "task"` | Run headlessly; delete the newly created Sandbox when finished |
| `ug cloud codex exec "task"` | Run Codex headlessly with the same cleanup behavior |
| `ug cloud --id ID claude --resume UUID` | Resume an exact Claude conversation in an existing Sandbox |
| `ug cloud --id ID codex resume --last` | Resume Codex in an existing Sandbox |
| `ug cloud list` | List your Sandboxes |
| `ug cloud shell ID` | Open a login shell in the Sandbox, in the agent's working directory |
| `ug cloud delete ID` | Delete; ug asks for confirmation, `--yes` skips it |

Deprecated spellings still work with a warning: `--sandbox` for `--id`, `ug cloud --resume AGENT`
for `ug cloud resume AGENT`, and `ug cloud ssh` for `ug cloud shell`. `--sandbox` after the agent
name is always the agent's option (for Codex, its sandbox policy).

Use `--directory /absolute/remote/path` to select a remote project, for the agent and for
`ug cloud shell`. Codex global options may precede its command, for example
`ug cloud codex --model MODEL exec "task"`.

## Lifecycle

Interactive Sandboxes are retained. A plain launch always creates a new Sandbox and conversation.
Startup shows brief progress and the Sandbox ID; routine remote ug setup messages are hidden.
Warnings and prompts remain visible. The launcher diagnostics go to stderr, so a headless run's
stdout carries only the agent's output.

The interactive session runs as a child of ug: when it ends — normally, on a disconnect, or on a
Ctrl-C the session handled — ug prints, once and locally on stderr, how to resume, open a shell
in, or delete the Sandbox (above the agent's own exit hints, which refer to remote-only paths).
If the connection was lost, it says so and that the Sandbox keeps running. The session's exit
code is the launch's exit code, and the terminal state is restored afterwards so the next prompt
is usable.

A Sandbox this run creates is deleted if anything fails before the agent takes over, including
Ctrl-C and SIGTERM or SIGHUP. Each Sandbox is created with a unique name, so a create that times
out is found by that name and deleted; if it has not appeared yet, the error names it — check
`ug cloud list` and delete it by ID. A Sandbox selected with `--id` is never deleted. Every
retained Sandbox prints its ID with the exact shell and delete commands.

New headless Sandboxes, including their files, are deleted after success or failure. Save
stdout/stderr locally, or reuse a Sandbox, when you need to keep files; automatic artifact or
transcript export is not included.

## Resume

`ug cloud resume [claude|codex]` reopens the last conversation in the same
workspace, profile and directory without a picker. Claude uses the exact session ID that this
launcher created; Codex uses `resume --last`. A missing Sandbox or conversation is an error, never
a silent new launch. Resume is interactive only and cannot be combined with `--id` or
native resume arguments.

A forked Claude conversation (`--fork-session`) has its own ID that ug cannot read back. The saved
shortcut keeps the earlier conversation rather than pointing at the wrong one, and the printed
resume command uses `--continue` in that Sandbox.

If onboarding ends before Claude writes a conversation, resume stops and suggests a new
conversation in the same Sandbox.

## Authentication

The launcher uses the Sandbox's service-mounted credential and repairs ug's configuration only when
the Sandbox has none. A Sandbox configured for another workspace, or for another profile or
authentication mode on the same workspace, is left unchanged and the launch stops with guidance,
because launching it could start a remote browser login, which ug cloud never starts. ug does not
upload your credentials.

SSH uses the Databricks CLI's own settings: its ProxyCommand reaches the Sandbox through workspace
port forwarding, and its host-key checking stays strict. The CLI re-pins the workspace-published
host key before every connection, so a key mismatch is a real warning sign, not a stale entry:
the launch stops and tells you to create a new Sandbox and report a persistent mismatch, never to
remove the pinned key.

## Terminal and limits

Terminal type, color variables and initial dimensions are forwarded; credentials and other local
environment variables are not. Native onboarding and trust prompts remain. Quota rejections stop
with the service's configured limit. Debug output from the Databricks CLI is inspected in memory
and never printed.

Not in this preview: live resize, detached or background runs, disconnect survival, shared-host
workspace routing, automatic project sync, and Windows.
