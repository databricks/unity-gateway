# Codex Desktop subagent Smart Routing

Codex Desktop routing is opt-in and routes only native `spawn_agent` calls. It uses the existing
Unity Gateway router through a native `PreToolUse` hook; it does not proxy inference, change the
parent model, configure Auto, or force a collaboration protocol. It supports native v1 plaintext
spawns and native v2 spawns with plaintext arguments, including code-mode collaboration.
Leave the child's model unspecified to let the router
choose; an explicitly named child model keeps that native choice.

Native 0.177.4 gives v2 tools a namespace, defaulting to `collaboration`. Its hook payload
concatenates that namespace and the function name: `collaborationspawn_agent`, not
`collaboration.spawn_agent` or the JavaScript export `collaboration__spawn_agent`.
Opt-in registers both legacy spawn names and this exact effective native name. A configured
`features.multi_agent_v2.tool_namespace` is honored, including when managed; UG never changes it.
Unrelated names ending in `spawn_agent` are not accepted by the Desktop runtime.

For UG-owned user catalogs, opt-in exposes collaboration to native code mode, using the same
preparation as routed Codex CLI launches. GPT parents such as 6.1 Sol keep their native v2 and
`code_mode_only` metadata; their spawn calls can then run through code mode with readable task
arguments. No messages are decrypted and encrypted direct calls remain unchanged.
Explicit `on` selects UG's configured model candidates, replacing an active foreign user catalog
reference with a UG-owned catalog. It does not copy foreign model rows, edit the foreign file,
or depend on unrelated catalog files existing. Managed catalog references stay authoritative;
their owner must enable `multi_agent_tools_in_code_mode` when needed. System-only foreign
references are also left untouched. Models using direct-only tools still need a plaintext
assignment to route.
Custom three-part UC service IDs remain exact; they are not treated as `system.ai` aliases.

The workspace endpoint and model source are separate choices. Using a workspace does not select
a particular Unity Catalog schema. Routing uses the effective UG-configured candidates, including
workspace policy restrictions, not models found in another tool's catalog. Custom IDs appear only
when they are legitimate UG candidates. Check the selected UG source before enabling if the model
list is unexpected; do not override managed model-location policy.

The hook changes the model field in the native child assignment and leaves its task text untouched.
Desktop's native child header shows the selected model; the hook emits no success notification or
extra instruction for the parent to repeat. Native v1 chooses nicknames such as “Gauss”; UG does
not rename those cards. Routing decisions and their rationale remain available in the existing
logs. Child completion establishes that the child ran successfully. Disabled, unsupported, and
unsuccessful routing leaves the native assignment unchanged.

Controls in this release run from the terminal. Desktop chat commands `$smart-router on`,
`$smart-router off`, and `$smart-router logs` are not supported; the existing skill controls
UG-launched CLI sessions. Recorded Desktop decisions can be read with
`ug smart-router-logs --harness codex --session <session-id> --format table`.
CLI sessions bypass the Desktop hook. Catalog setup uses Codex's shared config, so it can also
change the available model list in bare `codex`.

Configure Codex first, then enable the user-level hook:

```bash
ug configure --agents codex --user
ug codex-desktop-smart-routing on --user
```

For `codex-desktop-smart-routing`, `--user` is an optional compatibility flag: every
action always uses user-level hooks, with or without the flag.
When user writes are suppressed by dry-run or machine-wide configuration, the control
reports that routing is unchanged. Pass dry-run as a root option:
`ug --dry-run codex-desktop-smart-routing on`.

The command writes a UG-owned handler in `~/.codex/hooks.json` (or the active
`CODEX_HOME/hooks.json`) and an ownership record in `~/.ucode/codex-desktop-routing.json`.
The record contains no credentials and tracks one configured home/workspace per user.
When no native catalog is configured, `on` creates a UG-owned catalog from configured workspace
candidates, validates it with the installed Codex executable, and adds its `model_catalog_json`
reference to the user's native config. Bundled Codex entries supply metadata for matching models;
unconfigured bundled models are not added to the picker. Re-running `on` repairs an existing
UG-owned standard catalog if it contains models outside the current candidate list and required
canonical aliases, and upgrades its code-mode collaboration exposure without changing native
model versions or tool modes. An active foreign user reference is backed up and replaced with
this candidate-only UG catalog; the original source file is neither read for models nor changed.
Re-running `on` upgrades an already enabled installation without requiring `off`.
Managed references remain unchanged. Catalog,
config, hook, and ownership changes roll back together on failure. The workspace policy controls
the candidate list; managed static lists do not gain extra models. The selected parent model,
provider, and unrelated settings are preserved. Unsupported managed sources or a different managed
workspace require correcting configuration before enabling routing.

Managed policies must list exact model IDs. Wildcard sources such as `system.ai.*` are
unsupported by Desktop routing, even when ordinary Codex configuration expands them successfully.
`on` refuses to enable routing for these policies; rerunning configure alone does not resolve
the restriction. This release requires an explicit model list from the workspace administrator.

The ownership record backs up catalog contents changed by opt-in and fingerprints the installed
version. `off` restores that backup and the original foreign user reference (or removes a newly
added reference) while those changes
remain unchanged. Other native settings are preserved. Catalog/reference edits or a different
workspace/provider/policy preserve the current configuration with recovery guidance.
Restoration failures retain a disabled record and its backup so `off` can be retried.
A policy change also retains ownership history while the installed catalog is unchanged;
`on` refuses to replace it with a different policy's models until normal configure establishes
the new baseline. Normal configure releases this history even while routing is disabled.

Ordinary `ug configure` still preserves an active foreign app reference. Explicit routing `on`
is the choice to use UG's candidate catalog. Foreign source edits after selection do not change
UG's model list; edited UG catalogs and replaced references retain existing ownership protections.

If an older catalog left Desktop on a model outside UG's configured candidates, select a model available in the
configured workspace before starting a fresh conversation. Catalog repair preserves the saved
parent selection and warns when that saved model is absent. It never maps an arbitrary custom ID
to `system.ai`; a missing parent model can fail before any subagent hook runs.

Candidates must match exact IDs in the native catalog, including hidden canonical GPT aliases;
an inventory entry alone is insufficient. After setup, missing catalogs, unsupported models,
malformed hook files,
authentication/router failures, encrypted assignments, and rejected selections preserve the
original native input. A router-selected model is emitted only when its exact canonical native
ID is present in that catalog.
After the router responds, the hook rechecks the opt-in and session configuration before
recording or applying the decision. Disabling routing while selection is in flight discards
that response.

Approve this one `PreToolUse` handler in the Desktop hook UI. Do not choose the top-level option
that trusts all hooks. Quit and reopen Desktop, then start a fresh conversation after enabling or
changing configuration. Threads created before that opt-in do not route, because their loaded
provider/catalog may belong to a previous workspace. If the UI
does not expose hooks, run the bundled CLI's native hook approval flow from the Desktop app's
embedded executable, then restart Desktop. On macOS the pinned build normally contains:

```bash
"/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
```

If the app bundle uses another resource path, locate its `codex-cli/bin/codex` sibling and first
launch that absolute executable with no `/hooks` argument. Then type `/hooks` interactively in
the running CLI. At the handler level, press `t` for this selected handler only;
do not press `t` at the top-level hook list, which trusts every hook.

### Native verification journey

After a hook-declaration change, run `ug codex-desktop-smart-routing on --user` again. Native
approval may need renewal for this one handler. UG preserves saved native trust and never approves
the changed handler. Approve only UG's handler if Desktop marks it untrusted, then quit and reopen
Desktop. The redacted trace added for the current follow-up leaves the matcher and command intact.
Select an available UG GPT model, then start a fresh conversation. Do not keep using a previous
custom parent unless it is actually in UG's configured candidate list.

If a file-read answer has no corresponding decision, do not infer that a child or routing hook
ran. The read-only `scripts/diagnose_codex_desktop_routing.py` can be run with the installed UG
tool's Python, passing the test file and, only when known, an optional exact parent model. It reports
installation paths/version, current guard checks, catalog/code-mode metadata, saved hook trust,
recorded spawn/hook events, and decision timestamps relative to the file's current mtime.
It does not read the test file's contents, authenticate, run inference, modify hook trust, or
print assignments, credentials, complete configs, or hook commands. Saved trust and reconstructed
guard checks are not proof that the native hook ran. Code-mode source containing a spawn name
is only a hint; correlated native child records provide stronger evidence. A decision predating
the file's current mtime may explain a verifier cutoff false negative.

Omit the optional model argument when the actual parent slug is unknown. It is an exact filter,
not an alias lookup. The diagnostic discovers parents using user-message file markers or the newest
Desktop parent; child sessions and tool-only mentions do not establish a parent match. It scans
at most 100 session files with bounded tails and reports scan limits, historical marker timestamps,
and actual parent models. Catalog mode summaries and recent decisions remain available even when
no parent matches. A marker does not prove inference completed, and no match does not prove no route.

When delegation is confirmed but routing has no decision, use
`scripts/diagnose_codex_desktop_hook_admission.py SESSION_ID` with the installed UG tool's
Python. It uses the app's bundled native executable and the recorded parent workspace for one
bounded `hooks/list` RPC. It reports only the owned handler's effective `enabled`, `trustStatus`,
matcher, and discovery error/warning counts. No approval, configuration write, thread resume,
or inference is requested. Native app-server startup may create its normal local logs/state.
This is fresh native configuration discovery, not the running Desktop thread's loaded snapshot.
An enabled but `untrusted` or `modified` handler is not admitted; saved approval hashes alone
cannot establish admission. A trusted result still does not prove invocation or readable input.
Native 0.177.4 does not persist `HookStarted` or `HookCompleted` events in rollouts, so missing
rollout hook events cannot establish a dispatch bypass.

For a fresh controlled attempt, the hook also retains its last 12 outcomes in
`CODEX_HOME/ug-desktop-routing-diagnostics.jsonl`. Read them with:

```bash
ug codex-desktop-routing-diagnostics
```

Each row records only time, hook stage, outcome, a fixed reason code, the recognized spawn tool
name, a short hash of the native session ID, and (on errors) the exception class. It never stores
the prompt, model, workspace, token, exception message, or hook input. A row proves UG's hook
function ran and shows whether a runtime guard, authentication, router selection, or exception
stopped routing. An empty result means no trace was retained; it cannot distinguish a hook that
did not run from a local trace-write failure. The command and matcher are unchanged, so this
instrumentation does not require re-approval unless Desktop itself reports the handler untrusted.

This is the manual macOS procedure. The repository's macOS integration journey automates native
handler approval, routed child completion, explicit-model bypass, and off fallback; this section
adds the user-level controlled router-failure check.
Use a workspace with at least two routable models, select a parent model, and complete onboarding
before starting. Create an unpredictable input:

```bash
test_dir=$(mktemp -d /tmp/ug-desktop-routing.XXXXXX)
openssl rand -hex 3 > "$test_dir/input.txt"
printf '%s\n' "$test_dir/input.txt"
```

After enabling and approving routing, quit and reopen Desktop, then start a fresh conversation.
Ask the parent to keep its own model unchanged, delegate to a new child without naming the child
model, have the child read the printed file with a tool, wait for it, and return only its contents.
Repeat with each configured parent family, including a GPT v2 parent such as 6.1 Sol and an OSS
v1 parent. For a custom service, select its exact three-part name. Confirm the GPT parent remains
v2 in its native `turn_context`; changing it to v1 is not a passing result.

Each parent-family journey passes only when all of these are true:

- The native child header shows the selected model, and the original assignment is unchanged;
  native nicknames and v2 task paths are preserved. The successful hook response contains no
  user-facing notice fields.
- The child completes and returns the exact random file value.
- The parent's native model is unchanged.
- The newest UG decision belongs to that parent session, and the child's native model equals the
  decision's `requested_model`. `ug smart-router-logs --harness codex --session <session-id>
  --format table` and the native session transcripts provide that evidence.

Then run `ug codex-desktop-smart-routing off --user`, restart Desktop, and repeat the delegation
with a fresh file and conversation. Native delegation may still complete, but UG must not change
the assignment or create a new routing decision for that session.

For router-failure fallback, quit Desktop and relaunch its executable from Terminal with an
invalid router name, such as `SMART_ROUTER_NAME=ug-desktop-routing-failure-probe`. Repeat with a
fresh file and conversation: the child may still complete, but UG must leave the assignment
unchanged and create no decision. If the workspace accepts that name and routing succeeds, use a name it
reliably rejects; do not fake the failure. Component tests also preserve fallback when routing
returns an error, so a manual run that cannot control the router leaves that part unverified.

Use `ug codex-desktop-smart-routing off --user` to remove only the handler owned by UG. Re-running
`on` is idempotent and refreshes its pinned absolute helper command. Unrelated hooks, settings, and
user edits are preserved. Edited groups remain on disk, but disabling the ownership record
makes their retained UG helper commands no-op. Re-enabling refuses conflicting edits.
`off` keeps the disabled ownership record to recognize edits and keep retained commands
disabled. Catalog changes owned by this opt-in are restored as described above. Catalogs that
predate opt-in or were subsequently written by ordinary configure remain under normal Codex
configuration ownership. Older routing installations without a catalog backup preserve their
existing catalog; after `off`, run `ug configure --agents codex --user` to refresh that picker.
Full `ug revert` also performs ordinary Codex configuration cleanup.
A successful `ug revert` deletes the record when no retained routing handler
needs it; edited hooks keep a disabled record. The lock file remains so concurrent commands
use the same lock.
`--global` is intentionally rejected: native Desktop hooks are
user-only, and the command does not touch global files. `ug revert` also removes the owned hook.

Ambient `SMART_ROUTER_CONFIG_VERSION`, parent routing, Auto settings, and native v2 settings do
not enable this integration or alter the parent session.

The hook reads the matching native transcript's `session_meta` and latest `turn_context`
records. It requires a Desktop/Databricks session, v1 or v2, and a matching parent model, workspace,
profile, home, and a thread created after the current opt-in before authentication. The configured
native model list must still match the opt-in snapshot. Reads are bounded to a 1 MiB first record and a 4 MiB
tail. Missing or incomplete evidence leaves the original request unchanged. The native hook
payload supplies `session_id`, `transcript_path`, `cwd`, and `model`; it does not supply
`session_meta`. The input shape was checked against Codex `rust-v0.174.0-alpha.17`
[`command_input`](https://github.com/openai/codex/blob/rust-v0.174.0-alpha.17/codex-rs/hooks/src/events/pre_tool_use.rs).

Catalog precedence is managed, user, then system. The CLI-only `ucode.config.toml` is excluded.
This first version supports the standard Databricks gateway provider and a native
catalog, preparing one at opt-in when absent. Selected native profiles, project
`.codex/config.toml` overrides, subscription relay
providers, dynamic workspace-selector headers, and encrypted direct v2 assignments are unsupported
and fail open without routing.
The Desktop and helper processes can have different environments, so environment-backed
workspace selectors cannot establish which workspace receives native inference.
Router compatibility is also
required; a catalog entry alone does not prove the router can select it. Rejected or unavailable
routes keep the original child request. No model list or recipe is hardcoded.

Ordinary `ug configure` and `--user` refresh an existing opt-in after Codex setup; `--global` and
dry-run do not change it. Refresh uses the catalog left by normal configure and releases any
earlier Desktop catalog backup. If configure removes the catalog/reference to restore native
discovery, routing is disabled with guidance; refresh does not put that catalog back.
Switching workspace/provider or losing all compatible candidates
disables the old opt-in with a warning; run `on` again after configuring a supported provider
and catalog. Removing or editing the owned hook also disables an existing opt-in during refresh.
Refresh and explicit controls share the ownership lock, so a concurrent `off` cannot be
undone by an already-running refresh. Refresh failures warn without failing the main configure command.
Successful refresh prints restart/new-conversation guidance when its routing snapshot changes;
an unchanged refresh preserves existing conversations without that notice.
Quit and reopen Desktop after reconfiguration so its loaded catalog
matches the files. `status` reports the preference and exact hook presence, not native trust or
completed inference. Machine-wide configure leaves the previous user's preference intact;
it does not make that preference effective in another workspace. Run user configure and
enable routing for the selected workspace before expecting routed child spawns.
This implementation has v1/v2 component coverage. A user-reported macOS run on compact-notice
head `adb9092e06d75cdc778dcd2531a928793042afbf` completed a child file read under a GPT-6.2 Sol
parent and showed GPT-6.1 Terra in the native child header. The silent hook output change in the
following head still needs a Mac retest. Local tests are not proof that every configured model
works live.
