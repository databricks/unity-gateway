# Cloud Agents in Databricks Sandbox (preview)

> **Preview.** `ug cloud` is a work in progress: commands, flags and behaviour can change or
> break without notice. Every `ug cloud` command prints a one-line preview notice on stderr.

`ug cloud` runs the whole Claude or Codex process in a Databricks Sandbox while you use your
local terminal. It uses your configured ug workspace, or an explicit `--profile` or `--workspace`
before the agent name. UG does not copy local files or credentials into the Sandbox.

Requirements: Linux or macOS, OpenSSH, Databricks CLI 1.29.0 or newer, and a Sandbox image that
provides the agent on its PATH, `uv` for the ug install the default falls back to when the
image's own ug is too old (see [ug version in the Sandbox](#ug-version-in-the-sandbox)), and the
Sandbox's service-mounted Databricks credential. Windows and shared-host workspace selection are
not supported yet. For [live resume](#resume), include `tmux`, Python 3.6 or newer, `stty` and terminfo for
`screen-256color` in the image.

## Command boundary

Options before the agent name belong to ug. A single quoted prompt submits a task.
Use an explicit agent name to pass agent options. For example,

- `--profile` before `claude` or `codex` selects the Databricks profile. After the agent name it
  is the agent's own profile option.
- `--resume` before the agent name is rejected; use `ug cloud resume`. After the agent name it is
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
| `ug cloud "Fix issue #142 in /Workspace/Shared/orders"` | Submit a task to the default agent and print its ID |
| `ug cloud claude "Review the SQL in /Workspace/Shared/orders"` | Submit a Claude Code task |
| `ug cloud codex "Review the tests in /Workspace/Shared/orders"` | Submit a Codex task |
| `ug cloud result TASK_ID` | Read a task's final answer from any computer signed in to the same account and workspace |
| `ug cloud resume` | Choose a running or saved conversation, or view a submitted task's result |
| `ug cloud resume claude` | Resume the last Claude conversation in its retained Sandbox |
| `ug cloud resume codex` | Resume the latest Codex conversation in the last retained Sandbox |
| `ug cloud --image-uri main.agents.agent-base:v1 claude` | Start a new Claude conversation in a new Sandbox created from that image |
| `ug cloud --id ID claude` | Start a new Claude conversation in an existing Sandbox |
| `ug cloud claude -p "task"` | Run headlessly; delete the newly created Sandbox when finished |
| `ug cloud codex exec "task"` | Run Codex headlessly with the same cleanup behavior |
| `ug cloud --id ID claude --resume UUID` | Resume an exact Claude conversation in an existing Sandbox |
| `ug cloud --id ID codex resume --last` | Resume Codex in an existing Sandbox |
| `ug cloud list` | List your Sandboxes |
| `ug cloud shell ID` | Open a login shell in the Sandbox, in the agent's working directory |
| `ug cloud delete ID` | Delete; ug asks for confirmation, `--yes` skips it |

Use `--id` to select a Sandbox and `ug cloud shell` to open one. `--sandbox` after the agent name is
always the agent's option (for Codex, its sandbox policy).

Use `--directory /absolute/remote/path` to select a remote project, for the agent and for
`ug cloud shell`. Codex global options may precede its command, for example
`ug cloud codex --model MODEL exec "task"`.

## Submit a task

Include a prompt to run without an interactive terminal. Each command waits for the Sandbox
to start and the remote worker to accept the task. It prints only the task ID to stdout.
You can close your laptop after you receive the ID.

```bash
task=$(ug cloud codex "Check the queries in /Workspace/Shared/orders for duplicate joins.")
ug cloud result "$task"
```

Use `ug cloud "…"` for the workspace default or specify the agent and model, for example
`ug cloud claude --model sonnet "…"`. Supply the prompt as one argument. To stay in an
interactive session, start the agent without a prompt and type your instructions there.
For scripts that need the answer immediately on stdout, `claude -p` and `codex exec` still wait.

`ug cloud result` exits with code 3 while the task runs, 0 when the answer is ready, and
1 on failure or interruption. Run it again later or select the task ID in `ug cloud resume`.
A task runs noninteractively. Selecting it reads its result, without starting another agent.

### Storage and cleanup

The worker needs `tmux` and write access to your workspace home. UG stores the task ID,
agent, Sandbox ID, status and up to 1 MiB of answer text under
`/Users/<user>/.ug-cloud-tasks`. The answer can contain sensitive data. Keep prompts and
outputs free of secrets. Records remain after compute is deleted until you remove them with
`ug cloud result TASK_ID --delete`.

A new task uses temporary storage with a one-hour inactivity timeout. The worker requests
Sandbox deletion after saving the result, including on agent failure. Push changes to Git or
save files to a workspace path or volume before the task ends. Only the answer is captured.
With `--id`, the worker keeps the existing Sandbox and its inactivity settings.

Stopping a Sandbox ends the task. If interrupted, or if workspace access or cleanup fails,
check `ug cloud list` and remove any remaining task Sandbox with `ug cloud delete ID`.
If the final upload fails, check `~/.ug-cloud/tasks/TASK_ID/result.json` in the Sandbox
before it stops. For a fresh, empty default project only, UG passes Codex
`--skip-git-repo-check`. For other directories, use a trusted Git checkout.

## Lifecycle

Each interactive launch starts a new conversation in a new Sandbox unless you use
`--id` or `resume`. UG asks for a persistent home for new interactive Sandboxes, including
those created from custom images. Files under `/home/sandbox-agent`, including the default
project and saved agent conversations, survive a stop and restart. A stop ends running
processes, so check the last saved result before continuing an interrupted task.

Only the Sandbox home persists. A Claude config directory (`CLAUDE_CONFIG_DIR`), a Codex home
(`CODEX_HOME`) or a project directory (`--directory`) that you point outside
`/home/sandbox-agent` is lost on a stop, and so are the conversations stored there. Resume
looks for the Claude conversation under the Sandbox's own `CLAUDE_CONFIG_DIR`, falling back to
`~/.claude`. Codex uses `resume --last` and finds whatever Codex home the Sandbox's login shell
sets.

Sandbox is in Beta and is not currently charged. Once charges apply,
[home storage is billed until you delete the Sandbox](https://docs.databricks.com/aws/en/compute/serverless/sandbox#usage-costs),
even while it is stopped. Save anything you want to keep elsewhere before running
`ug cloud delete ID`.

Persistent storage depends on the workspace being eligible for it. When the service refuses
persistent storage for that reason, UG retries the create once with temporary storage and prints
a warning that the Sandbox is ephemeral and its files and history are lost when it stops. Any other
create error stops the launch and never falls back to temporary storage.

To use temporary storage, run `ug cloud --ephemeral` or `ug cloud --ephemeral codex`.
Set `UG_CLOUD_EPHEMERAL=1` to make this your default, including for custom images.
UG always sends the storage choice explicitly, so a workspace default cannot make a temporary
Sandbox persistent. These interactive Sandboxes stay available after you disconnect, but their
files and conversations are lost when the Sandbox stops.

Storage is chosen only when a Sandbox is created. `--id` and `resume` reuse an existing Sandbox
with the storage it started with: `--ephemeral` on the command line is refused with them, while a
`UG_CLOUD_EPHEMERAL=1` default is ignored.

Startup shows brief progress and the Sandbox ID. Routine remote ug setup messages are hidden.
Warnings and prompts remain visible. The launcher diagnostics go to stderr, so a headless run's
stdout carries only the agent's output.

For interactive launches, the local ug process waits for its SSH client. When the connection ends, ug restores the
terminal and prints commands to resume, open a shell or delete the Sandbox. If you exit the
agent normally, ug returns its exit code. Losing SSH can leave the remote agent running.

A Sandbox this run creates is deleted if anything fails before the agent takes over, including
Ctrl-C and SIGTERM or SIGHUP. Each Sandbox is created with a unique name, so a create that times
out is found by that name and deleted; if it has not appeared yet, the error names it — check
`ug cloud list` and delete it by ID. A Sandbox selected with `--id` is never deleted. Every
retained Sandbox prints its ID with the exact shell and delete commands.

One-off tasks such as `ug cloud claude -p "task"` and `ug cloud codex exec "task"` use
ephemeral storage. UG deletes a Sandbox it created for the task on success or failure.
Redirect stdout to a local file or use `--id` to keep results in an existing Sandbox.

## Resume

Run `ug cloud resume` on any computer signed in to the same Databricks workspace with your
account. Type part of a Claude Code or Codex title and press Enter. To limit the list to a
project, run `ug cloud --directory /path/to/project resume`.
A computer that has never used ug needs a configured ug workspace (`ug configure`) or
`--profile` or `--workspace` before `resume`. Search matches the whole title, including words
past where the list clips it.

| Status | What happens when you select the session |
|---|---|
| Detached | Reconnect to the running terminal to check progress or read the result. |
| Attached | Transfer that terminal to this computer. Other terminals stay connected. |
| Saved | Reopen the conversation in a new terminal in the original project directory. |
| Saved · stopped | Start the Sandbox first, then reopen the conversation. |

Opening the list, filtering it or cancelling with Ctrl-C leaves stopped Sandboxes stopped.
A stop ends the agent process. **Review the last response and ask the agent to continue.**
UG never resubmits a prompt for you. If the conversation is missing, UG stops instead of
opening a different task in the same directory.

If a running Sandbox can't be reached over SSH, or your saved sessions can't be read, the list
says so. When nothing else is found, UG asks whether to reopen a conversation saved on this
computer instead of stopping. A shortcut to a stopped Sandbox restarts it, as the picker does.
Reading saved sessions lists every Sandbox together and gives up after 20 seconds.

Running sessions appear first. UG reads their live terminal titles over SSH. If two titles
match, use the short terminal ID to tell them apart. The picker uses that ID to reconnect
and the agent's own conversation ID to reopen saved history. A conversation appears only once,
even if saved under several terminals, and a running terminal hides its own saved copy.
Reopening a saved conversation names one terminal for that Sandbox, agent and conversation, so
a second computer reconnects to the first one's terminal instead of starting another agent.
If two computers restart the same stopped Sandbox together, the later one waits for it to
start. Quota and permission errors are shown and leave the Sandbox stopped. A saved
conversation reopens in its original project directory. If that directory is gone, UG stops
and names it instead of creating an empty one.

With `tmux` and `python3` in the Sandbox, each interactive session except a forked Claude
session (`--fork-session`) has its own remote terminal. The terminal's socket and exit
record live in `~/.ug-cloud` in the Sandbox. A local terminal type the image has no terminfo for,
such as `xterm-ghostty`, runs as `xterm-256color`. If your
connection drops, you can reconnect to watch the agent work or read its result. A running
agent keeps its original options. Omit additional agent arguments when reconnecting.

### What gets saved

For interactive launches with a persistent home, UG's terminal wrapper saves the agent name,
conversation ID and project directory once the ID is known. For a fresh Codex session, UG
associates an open rollout with the agent process; if it cannot identify one unambiguously,
no bookmark is saved. On exit, UG updates the title from the agent's generated title. A new or
changed title appears after exit; a crash or inactivity stop can lose that update. The watcher
stops after seven days, so a later exit will not update the bookmark. A previously saved title is
retained if no new title is available. Titles can contain conversation text and
receive best-effort redaction of common credential formats.

The wrapper uses the Sandbox's own workspace and mounted credential, never ambient Databricks
variables or profiles. Bookmark failures do not delay the agent. Saved sessions need live-terminal
support in the image (tmux and the other prerequisites); launches without it cannot be listed
after a stop. If an assigned terminal's records cannot be updated, UG refuses the launch to avoid
starting a second writer on a later resume.

The record lives in your Databricks workspace home under
`.ug-cloud-<sandbox-hash>/<terminal-id>.json` and requires workspace file access.
Workspace permissions apply. Prompts and replies are not uploaded as separate fields. The conversation
history stays in the Sandbox home. After deleting a Sandbox, `ug cloud delete ID` also
removes its saved session records and the empty folder. If you delete the Sandbox outside
UG or workspace cleanup fails, those records may remain. A new Sandbox with the same
name won't inherit them.

### Local shortcuts and older sessions

When no running or saved sessions are listed, UG reopens the latest local conversation for this directory.
To skip the picker, use `ug cloud resume claude` or `ug cloud resume codex`. These shortcuts
use the last conversation saved **on this computer** for that agent and remote directory.
If the agent has exited, the shortcut reopens its saved conversation. Claude uses the session ID
from the original launch and Codex uses `resume --last`, or the exact conversation ID when it
came from a saved session. An explicit native Codex `resume --last` does not identify the
conversation to UG in advance, so it cannot claim that conversation against another launch; stop
any other writer before using it. UG only treats the agent as exited when the terminal recorded its exit. If the terminal is gone without one, which can follow a
killed tmux server, resume stops and prints the commands to inspect the Sandbox, reopen the
conversation once you know the agent is stopped, or start a new one, so two agents never write
to the same conversation. Sessions created by older launchers
also use this path. Images missing a requirement, or runs where the shortcut cannot be saved, show a warning and use
the original `script` terminal where a disconnect can interrupt the task. The requirements are
`tmux`, Python 3.6 or newer, terminfo for `screen-256color`, a writable `~/.ug-cloud` and a home
directory path of 36 characters or fewer. An exact claimed resume refuses to launch without terminal
support rather than falling back, so another opener cannot start a second writer. A new Sandbox is
deleted if its terminal fails before the agent starts, and the shortcut it replaced is put back. A new launch that replaces the
shortcut of a still-running agent in the same Sandbox says how to reach that agent. Resuming a conversation doesn't retry interrupted
work. Resume is interactive only and cannot be combined with `--id` or native resume arguments.

Live resume works only while the Sandbox and terminal are running. Check the inactivity
timeout in `ug cloud list` and save important results outside ephemeral storage. A stopped
Sandbox without a persistent home cannot be restarted.

A forked Claude conversation (`--fork-session`) has its own ID that ug cannot read back. The saved
shortcut keeps the earlier conversation rather than pointing at the wrong one, and the printed
resume command uses `--continue` in that Sandbox.

If Claude exits before writing a conversation, resume stops and suggests a new
conversation in the same Sandbox.

## ug version in the Sandbox

By default, UG checks whether the image's copy can report the workspace coding agent config
and, for new persistent interactive sessions, save conversations. When needed, UG installs a
matching build in the Sandbox under `~/.local/bin`. The original image stays intact.
In `ug cloud shell`, run `~/.local/bin/ug` to use the matching build.

| Value | Sandbox ug |
|---|---|
| `auto` (default) | Use the image's ug when it supports the launch. Fall back to `local` if a required capability is missing. Submitted tasks require a ug with task worker support. One-off tasks don't require session saving. |
| `local` | Your build, always installed — for testing unreleased code. A clean checkout or `ug upgrade` install whose commit is on GitHub installs that exact commit from `github.com/databricks/unity-gateway`. A plain release installed from a package index (`uv tool install unity-gateway`, see PYPI.md) installs that release's tag from GitHub. A checkout with uncommitted or unpushed changes, or an install from a file, is built locally with `uv build --wheel` and streamed to the Sandbox over SSH. |
| `image` | The Sandbox image's ug only. An image whose ug predates `ug cloud-probe` uses the compatibility startup, and a launch is refused when this machine applies a config the image's ug cannot report. A reused Sandbox that got a managed ug earlier still runs the image's: `ug cloud` removes `~/.local/bin` from the PATH of its own probe, configure and launch commands. |
| `0.2.1` | Exactly that release (tag `v0.2.1`) from GitHub. |
| `git:<ref>` | A branch, tag or commit from GitHub. Only a full 40-character commit is reused on later launches; a branch or tag is installed again each time. |

Set it with the option before the agent name, `ug cloud --ug-version 0.2.1 claude`, or with the
`UG_CLOUD_UG_VERSION` environment variable; the option wins. A reused Sandbox (`--id`, `resume`) goes
through the same check, so a ug that already matches costs one version check and no install.

`ug cloud` records what it installed in `~/.local/state/ug-cloud/ug-origin.json` on the Sandbox, and
skips the install only when the installed version and that record both match. After an install it
checks the version the Sandbox's ug reports and refuses the launch if it differs.

Each launch prints one line to stderr (never stdout), for example
`Sandbox ug 0.2.1 (from image)`, `Sandbox ug 0.2.1+577.g43750186 (installed: the image's ug 0.2.0
predates ug cloud)`, or `Sandbox ug 0.2.1+577.g43750186 (installed to match your local ug)`. The
line ends with `from image`, `installed: the image's ug <version> predates ug cloud` or
`already matched: the image's ug <version> predates ug cloud` (the `auto` fallback; `installed: the
image has no usable ug` when the image has none), `already matched`, `installed 0.2.1` (or `installed git:main`), or `installed to match your local ug`.

Timing: a first install takes about 10 seconds from GitHub (about 7 for a release) and a wheel
install about 2 seconds plus the local build; a warm install is faster, and an already matching ug
adds about one SSH round trip. The install is allowed up to 300 seconds. If it fails, the error
names the source; when the Sandbox cannot reach github.com it says so, and `--ug-version image`
launches with the image's ug instead.

If ug cannot tell which build this machine runs (for example, it was installed from a wheel in a
temporary directory that is gone), the launch stops with that guidance before the agent starts; a
Sandbox this run created is deleted. An explicit `--ug-version local` stops before creating one.
Reinstall ug with `ug upgrade`, or pass `--ug-version 0.2.1`, `--ug-version git:<ref>` or
`--ug-version image`.

ug only ever installs its own source from the public GitHub repository, never from a package
index, so every build a Sandbox runs traces to an exact commit or tag. Dependencies resolve through
uv's defaults, as `ug upgrade` does locally. Without `--image-uri` (below), the Sandbox service
chooses the image.

## Sandbox image

`--image-uri <catalog>.<schema>.<artifact>:<tag>` (or `UG_CLOUD_IMAGE_URI`; the option wins) creates
the new Sandbox from that Unity Catalog image instead of the default agent image:

```
ug cloud --image-uri main.agents.agent-base:v1 claude
```

It applies only to a Sandbox this run creates. An existing Sandbox keeps the image it started from,
so `--image-uri` with `--id` or `resume` is refused before anything is created; a
`UG_CLOUD_IMAGE_URI` default is ignored in those cases, with a note. The launch prints the image
beside the Sandbox ID, for example `Sandbox: sunny-dolphin-7669 (image main.agents.agent-base:v1)`.
ug only checks that the value looks like `a.b.c:tag`; the Sandbox API decides whether the image
exists and is accessible to you, and its error is shown as `Could not create a Sandbox from image
...: <reason>`.

UG uses the Databricks CLI to call `POST /api/2.0/sandboxes` for every new Sandbox, the same
request `databricks sandbox create` makes. It always sets `spec.storage.persistence_enabled` for
the launch mode and adds `spec.environment.image_uri` only when you choose an image. Because
that call can return before the Sandbox is running, UG then waits for the Running state (up to
five minutes, separate from the remote command timeouts) and deletes the Sandbox it created
if it stops or never starts.

What the image must provide, since ug cannot check these cheaply beforehand:

- **ug.** With the default `--ug-version auto`, an image with no ug (or one too old) gets this
  machine's ug installed, as for any old image. `--ug-version image` on an image without ug is
  refused with a message to use `auto` or an image that includes ug.
- **uv and Python.** Installing ug needs `uv` on the image's login PATH. Without it the launch
  stops with `This Sandbox image has no uv ...` and deletes the Sandbox it created. Use an image
  based on the default agent image, or one that includes uv; or pass `--ug-version image` when the
  image already has a working ug.
- **The agent (`claude` or `codex`) and the Sandbox's service-mounted Databricks credential.** There is no
  pre-launch check for the agent: a missing one surfaces as the Sandbox's own ug error when the
  agent starts.

An administrator-set default image through the coding agent configuration is not part of this
option.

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

The Databricks CLI's tunnel prints progress lines to stderr. For agent launches, ug writes them to a
private log under `~/.ucode/cloud-logs` (the newest 20 are kept) instead of your terminal. A failed
connection shows the last few lines of that log, redacted, and the log's path. `ug cloud shell` keeps
tunnel output on stderr so authentication and connection errors remain visible after handoff to SSH.

## Coding agent configuration

A Sandbox applies the same workspace coding agent configuration (the managed config your admin
publishes) that this machine applies for the same workspace. The Sandbox's ug reads the config it
saved when it was configured with the Sandbox's service-mounted credential, so the Sandbox does not
need your local files.

Before the agent starts, `ug cloud` compares a receipt from each side: the workspace and the
config's update time (`rev`), the revision the server assigned when the config was last changed.
Two receipts match when their workspace and revision are equal — both sides resolve per-user
overrides as the same Sandbox identity, so an equal revision means the same config. A short hash
of the config's content stays in the receipt for display and debugging, and is compared only when
a receipt predates the revision. A matching Sandbox prints one line:

    Sandbox applied coding agent config rev 2026-12-01T09:00:00Z (0123456789ab), matches local

A local agent launch that applies a workspace config prints `Coding agent config: <workspace> rev ...
(...)`; a launch with no config prints only the existing "using your own settings" note. The
Sandbox's ug prints its line even with quiet startup, so its startup output shows which config it
applies.

The launch is refused before the agent starts when:

- the Sandbox applies a different config, or none while this machine applies one, or cannot read its
  config; an owned Sandbox is deleted and a Sandbox selected with `--id` is kept with its commands.
  The Sandbox signs in as its own identity, so a per-identity override can make its config differ
  even when the workspace config matches. Run `ug configure` inside the Sandbox to refresh its copy;
- the Sandbox's ug is too old to report its config and this machine applies one (the default
  `--ug-version auto` installs a ug that can when the image's own is too old; see below);
- this machine's installed policy is for another workspace, or the workspace's config needs a newer
  ug, or the config does not enable the agent you ran. These are checked before any Sandbox is created.

When this machine applies no config and the Sandbox applies one, the launch proceeds with a warning.
When the Sandbox's read fails and this machine applies none, the launch proceeds with a warning that
the Sandbox was not verified.

Enforcement in a Sandbox is per user and server-side. `ug configure` writes machine-wide (root-owned)
Claude and Codex settings on a machine; a Sandbox launch never installs them, and without sudo a Sandbox
may not be able to write them, so the Sandbox relies on its per-user settings and the server. The
`UG_FORCE_AGENT_CONFIG` setting is forwarded so both sides include opt-in configs.

A launch applies the saved copy of the config and reads the workspace only when none is saved, as
local launches do. The `ug cloud` check also asks the workspace for the config once per launch, to
refuse a config the Sandbox's ug cannot read. Skills are downloaded only by `ug configure`; a launch refreshes skills already downloaded,
at most once per update interval.

## Headless Claude permission mode

A headless `ug cloud claude -p "task"` runs Claude with `--permission-mode auto` in the Sandbox. The
default applies only when you did not choose a mode: no `--permission-mode` or
`--dangerously-skip-permissions` on the command line, and no `permissions.defaultMode` in the settings
that apply (managed, project, user, ucode's settings, or a `--settings` value). A mode set in the
workspace config therefore wins. `--allow-dangerously-skip-permissions` only makes bypass available;
it does not select a mode, so the auto default still applies. BOM-prefixed native settings are read
like Claude reads them; if a settings file cannot be inspected, ug does not add the auto override.

The default needs the Sandbox to run a ug that reads the request. Under the default `auto`, a
Sandbox image's ug that supports ug cloud is used as-is, so the mode applies when that ug reads
the request; an image whose ug is too old falls back to your own build, which does. Pass
`--ug-version local` (or a release or git build) to always run a ug that includes it. An image's
ug that predates the request ignores it, so `--ug-version image` runs Claude in its default mode.
Interactive sessions and Codex are unaffected.

## Claude onboarding and folder trust

Only in a Sandbox, and only for an interactive `ug cloud claude` run, ug writes Claude's onboarding
flag and folder-trust flag before Claude starts. It trusts the launch directory (`--directory`, by
default `/home/sandbox-agent/project`) and no other: not your home directory, not `/`, and no other
project. The edit goes to `$CLAUDE_CONFIG_DIR/.claude.json`, or `~/.claude.json`, inside the
Sandbox, and keeps every other key and project. Headless runs, Codex and your local Claude are
unaffected. If the file cannot be read or is not a JSON object, it is left unchanged and the launch
continues.

## Terminal and limits

Terminal type, color variables and initial dimensions are forwarded; credentials and other local
environment variables are not. Claude's onboarding and folder-trust prompts are pre-accepted for the
launch directory only (see [Claude onboarding and folder trust](#claude-onboarding-and-folder-trust)).
Quota rejections stop
with the service's configured limit. Debug output from the Databricks CLI is inspected in memory
and never printed. A headless run's remote output wraps to your terminal's width when stderr is a
terminal.

Set `UG_CLOUD_TIMING=1` to print one stderr line with how long each launch phase took (also when the
launch fails), for example `Timings: resolve 0.1s · create 12.3s · ... · total 39.4s`.

This preview doesn't support live resize, shared-host workspace
routing, automatic project sync or Windows.

## Live integration tests

`tests/cloud_integration/` drives the installed `ug cloud` against a real Sandbox: list, headless
Claude and Codex round trips, cleanup after success and failure, `--ug-version` selection, config
parity with the workspace, and a kept Sandbox's `--id` reuse and `delete`. They are skipped unless
`UG_CLOUD_IT_PROFILE` names a Databricks CLI profile, create billable Sandboxes (about five per
run), and delete only the Sandboxes they created. See `tests/cloud_integration/README.md`.
