# Codex Managed Routing Hooks

See [MDM deployment](../scripts/mdm/README.md#codex-smart-routing-hooks) for setup,
ownership, fallback, and cleanup behavior.

UG uses Codex's native administrator hook requirements, not user approval state.
The verified Codex baseline is `rust-v0.171.0`, commit
`ccf9be8cc458bd6b8336fe84d68d8893f2691a5e`:

- [`ManagedHooksRequirementsToml`](https://github.com/openai/codex/blob/ccf9be8cc458bd6b8336fe84d68d8893f2691a5e/codex-rs/config/src/hook_config.rs)
  flattens hook events into the requirements `[hooks]` table.
- [`append_managed_requirement_handlers`](https://github.com/openai/codex/blob/ccf9be8cc458bd6b8336fe84d68d8893f2691a5e/codex-rs/hooks/src/engine/discovery.rs)
  registers those handlers as managed, separately from session/user/project hooks.
- [`requirements_managed_hooks_execute_from_managed_dir`](https://github.com/openai/codex/blob/ccf9be8cc458bd6b8336fe84d68d8893f2691a5e/codex-rs/hooks/src/engine/mod_tests.rs)
  exercises the managed source's real command execution.

A published global rebuild composes retained external hooks and trust restrictions before
atomically replacing requirements. Unreadable previous policy or ownership blocks the rebuild;
a failed write restores the previous files. A successful rebuild still withdraws settings
removed from the published configuration.

Upgrade and revert remove the exact hook groups in the protected ownership record,
including older hook shapes. Interrupted upgrades journal both sets of definitions;
recorded commands are never executed during cleanup. Only the current fixed hook
shape qualifies for managed launch routing. Published revert keeps unrelated managed
hooks and their trust restrictions. When `--preserve-sessions` defers requirements,
the hook provisioner also leaves that file and its ownership journal unchanged.

If UG cannot write the managed launch session, it warns once and starts Codex with smart
routing off for that run. It keeps administrator policy in place and injects no user hooks.
Other launch failures still fail normally.

## Offline Native Validation

The Linux probe uses a real pinned Codex binary and a non-editable installation of the
current UG checkout in a disposable virtualenv. No workspace credentials are needed.
Install dependencies through your approved package proxy.

Run only in a disposable mount/network namespace. The probe refuses to run unless
`/etc` and `/opt` are tmpfs mounts and it is root **inside that namespace**. It copies
the input runtime, genuine Databricks CLI binary, and Codex binary into the temporary
`/opt/ug-native`, then provisions policy in temporary `/etc/codex`. Input paths stay
read-only. Do not substitute the machine's real `/etc`, `/opt`, or user home.

Example on Ubuntu 24.04, with absolute paths substituted for the three inputs:

```bash
sudo -n bwrap --ro-bind / / --dev /dev \
  --tmpfs /etc --ro-bind /etc/python3.12 /etc/python3.12 \
  --ro-bind /etc/ssl /etc/ssl \
  --tmpfs /opt --tmpfs /root --tmpfs /run \
  --unshare-net --unshare-pid --proc /proc --clearenv \
  --setenv TMPDIR /run --setenv HOME /root --setenv PATH /usr/bin:/bin \
  /usr/bin/python3.12 /absolute/checkout/scripts/validate_codex_admin_hooks.py \
  --runtime /absolute/disposable-venv \
  --codex /absolute/codex-0.171.0-binary \
  --databricks /absolute/databricks-cli-binary
```

All imported standard-library code must also be protected. If the host's Python library
contains group-writable code, use a protected disposable copy mounted read-only at
`/usr/lib/python3.12` for this probe, rather than changing host permissions.

The probe asserts native `hooks/list` reports UG's four handlers as managed/enabled,
an unrelated user hook remains untrusted and is not admitted, and no user settings change. It
starts a turn against an unreachable loopback-only provider, requiring actual
`hook/completed` context from UG's managed prompt handler. Separate runs exercise session
off and a direct non-UG process inheriting the same control environment. No hook approval
or inference success is fabricated. Provider failure is expected; this verifies hook
discovery, trust, dispatch, and session gating, not completed inference or gateway routing.

The probe calls the policy component directly after selecting global scope; it does
not authenticate or exercise the full public configure workflow. Component tests cover
configure scope guards, published rebuilds, runtime updates, interruption recovery,
foreign policy preservation, fixed operations, and process/session validation.
macOS native policy discovery and Windows ACL/process binding remain unverified.
Component tests accept Apple's relative `/etc` → `private/etc` link only when its
`/private/etc` target chain passes the same protected-path checks; native macOS
first-launch `ug configure --global` → `ug codex` with only UG hooks trusted remains
unverified.
The Windows guard requires protected ownership throughout the path ancestry. Inherited
permissions on shared Windows directories may cause provisioning to be refused; no ACLs
are relaxed automatically. Windows fleet support is not established by these Linux tests.
