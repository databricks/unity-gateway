# MDM provisioning E2E suite

`tests/e2e_mdm/` drives the real MDM fleet scripts end to end on a **disposable** host:
`scripts/mdm/{linux,macos,windows}-provision*` install ug, the Databricks CLI, Node.js,
Claude Code and Codex machine-wide and run the real `ug configure --global --mdm`;
`scripts/uninstall/*` take it all back out while preserving a foreign admin's policy.
No mocks, no fabricated state: the real scripts, real `ug`, real agents, and the real
read-only workspace described below.

**The suite mutates the machine it runs on.** It is excluded from normal unit
collection (`tests/conftest.py` lists it in `collect_ignore`), its conftest refuses to
load without `UG_MDM_E2E=1`, and it requires `--confcutdir=tests/e2e_mdm` so the
unit-suite plugins cannot run beside it:

```bash
UG_MDM_E2E=1 .venv/bin/pytest --confcutdir=tests/e2e_mdm tests/e2e_mdm -v
```

Never run it on your own machine; use the CI lanes in
`.github/workflows/mdm-e2e.yml` or an equivalent disposable runner with passwordless
sudo (Unix) or an elevated session (Windows). The harness contracts are pinned by
fast unit tests in `tests/test_e2e_mdm_harness.py`, which run everywhere.

## The shared read-only overrides workspace (two service principals)

The suite never writes workspace configuration; it reads one **shared, read-only
workspace** that an admin preconfigures once, with coding agent config overrides
enabled (`enableCodingAgentConfigOverrides`). Two service principals model the fleet
and the developer:

| Principal | Workspace role | OAuth secret scopes | Used for |
| --- | --- | --- | --- |
| **SP1 — provisioning** | Workspace Admin, **not** a member of any override group | `ai-gateway:read unity-catalog:read` (exactly what the provisioning scripts request) | Runs `ug configure --global --mdm`: an untargeted run resolves the base config, while the `$7`/`$8` (and `-Principal`/`-Group`) plumbing can resolve another user's or group's override. Resolving overrides for a target other than the caller requires the workspace-admin role (`CodingAgentConfigOverrideResolver`), which is exactly why the provisioning SP is admin. |
| **SP2 — caller/developer** | Non-admin developer; `workspace-access` plus AI Gateway query grants | minted M2M token with `all-apis` at runtime (the same scope `scripts/run_integration.py`'s `mint_m2m_token` uses — read-only scopes like `ai-gateway:read` reject inference) | Phase B: the unprivileged caller whose bearer the standard user's real Claude/Codex smoke turns use, and the `--principal` override target (the suite's group/principal plumbing checks resolve SP2's override, so configure one on the workspace). |

The workspace must publish a base coding agent config that enables Claude Code and
Codex, plus an override for SP2's principal and/or the `MDM_E2E_TEST_GROUP` group so
the thin override plumbing checks see a policy that differs from the base. The smoke
turns use small workspace-hosted models (the base config's defaults); no model is
named explicitly.

## Inputs

| Variable | Required | Meaning |
| --- | --- | --- |
| `UG_MDM_E2E` | yes (`1`) | The suite's opt-in guard; never set it on a non-disposable machine. |
| `MDM_E2E_WORKSPACE` | yes | The shared workspace URL (`https://…`; `http://` is rejected). |
| `MDM_E2E_PROVISION_CLIENT_ID` / `MDM_E2E_PROVISION_CLIENT_SECRET` | yes | SP1's OAuth client credentials. |
| `MDM_E2E_UG_REF` | no | The git ref `UG_REF` the provisioning scripts install (`main` by default; CI pins the tested SHA). |
| `MDM_E2E_CALLER_CLIENT_ID` / `MDM_E2E_CALLER_CLIENT_SECRET` | no | SP2's credentials; the smoke-turn test skips cleanly when unset. |
| `MDM_E2E_CALLER_BEARER` | no | A pre-minted caller token, instead of minting one from SP2. |
| `MDM_E2E_TEST_GROUP` | no | A workspace group with a configured override, for the `$8`/`-Group` plumbing check. The workflow defaults it to `ug-e2e-other-group` (override with `vars.MDM_E2E_TEST_GROUP`); the check skips when empty. |
| `MDM_E2E_TEST_PRINCIPAL` | no | SP2's principal (user email or SP application id), for the `$7`/`-Principal` plumbing check. Defaults to `MDM_E2E_CALLER_CLIENT_ID` when unset; the check skips when neither is set. |
| `MDM_E2E_WINDOWS_SYSTEM_CONTEXT` | no (`1`) | Runs the Windows re-provisioning leg through an `NT AUTHORITY\SYSTEM` scheduled task. |
| `MDM_E2E_WINDOWS_SHELL` | no | `powershell.exe` (5.1, default) or `pwsh.exe` (7): the shell the standard-user stage drives. |
| `MDM_E2E_ARTIFACT_DIR` | no | Where redacted failure diagnostics land (`mdm-e2e-artifacts` by default). |

Every secret (provisioning/caller client secrets, minted bearers, the ephemeral
standard user's password) is registered for redaction: transcripts and artifact files
never contain credential values, and secrets never cross the standard user's process
argv — per-call environment reaches that shell through a 0600 chowned env file (Unix)
or an ACL-restricted per-run `.ps1` behind a Limited S4U scheduled task (Windows).

## Stages

The tests run in file order and gate through the `lifecycle` fixture, so a later stage
fails loudly when an earlier one did not complete:

1. **Negative input validation** (no managed-file mutation): an `http://` workspace,
   principal + group together, and an unprivileged standard-user run are all rejected;
   the managed/rc snapshot is unchanged.
2. **Provisioning**: seeds a benign foreign key in the OS Claude managed settings
   file, then runs the real OS provisioning script with `UG_REF`.
3. **Artifacts, permissions, managed policies**: shared binaries outside any
   root/SYSTEM home; Windows `provisioned.json`, one HKLM `PATH` entry per shared dir,
   `icacls` Users `(RX)`; managed files exist; exactly one `# BEGIN/# END
   unity-gateway` block per present rc/profile file.
4. **Standard-user launch and smoke turns**: a fresh interactive login shell
   (macOS `zsh -ilc`, Linux `bash -ilc`, the configured Windows shell) launches
   `ug`/`claude`/`codex`; the aliases/functions inject `UG_SKIP_OS_SETTINGS=1`; a
   separate test (requires the launch stage) writes a conflicting user-level
   `ANTHROPIC_BASE_URL`, then completes real Claude Code and Codex turns to prove the
   managed policy wins. Asserts completed outcomes (answers and produced tokens),
   never banners.
5. **Idempotent re-provisioning** (single marked block, no duplicate HKLM PATH, the
   policy unchanged), the opt-in Windows **SYSTEM scheduled task** leg, and thin
   override plumbing (`MDM_E2E_TEST_GROUP` via `$8`/`-Group`, `MDM_E2E_TEST_PRINCIPAL`
   via `$7`/`-Principal`, including Windows's `UG_PRINCIPAL`/`UG_GROUPS` env
   fallback): the targeted policy differs from base and an untargeted rerun restores
   it, comparing the saved policy with `retrieved_time` stripped. Deep override
   semantics live in `tests/e2e_cuj/`.
6. **Uninstall and foreign-policy preservation**: a dry run changes nothing; the full
   `--all-users`/`-AllUsers` uninstall removes the marked blocks, the shared `ug`, the
   uv tools and `/etc/unitygateway` (Unix) or `%ProgramData%\UnityGateway` (Windows)
   machine files while restoring the pre-provisioning foreign key — the shared prefix
   (ownership witness, MDM Node.js) survives until `--remove-mdm-tools`/
   `-RemoveMdmTools`, which removes it; the Windows Intune leg also proves
   `windows-provision.ps1 -Uninstall` removes the whole deployment while preserving
   shared Git and the `LocalMachine` execution policy.

Failed tests dump a bounded, redacted command transcript plus every managed/profile
file under `MDM_E2E_ARTIFACT_DIR`.

## CI lanes

`.github/workflows/mdm-e2e.yml` runs the suite on disposable runners:
`ubuntu:24.04` (apt) and `rockylinux:9` (dnf) clean containers, an `ubuntu-24.04`
host runner, `macos-latest`, and a `windows-latest` matrix for PowerShell 5.1 and
PowerShell 7 (the latter with `MDM_E2E_WINDOWS_SYSTEM_CONTEXT=1`). The workflow
guards secrets to same-repo PRs and skips the lanes with a notice when the
workspace's secrets are not configured; see its plan job. A lane's live pass — not
collection or the unit tests — establishes this coverage.
