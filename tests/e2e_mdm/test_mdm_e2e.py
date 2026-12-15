"""The 3-OS MDM E2E journey: provision, launch, re-provision, and uninstall Unity
Gateway exactly the way an MDM fleet does, on a disposable host.

Every test runs the real provisioning/uninstall scripts from this checkout with the
real ``ug``, Databricks CLI, Claude Code and Codex, against the read-only shared
overrides workspace described in README.md. No mocks, no fabricated state. The suite
mutates machine-wide files, so it only runs under ``UG_MDM_E2E=1`` on a disposable
runner (see conftest.py's guard).

Stages run in file order and gate through the ``lifecycle`` fixture: negative input
validation first (no managed-file mutation), then provisioning, artifacts and
permissions, the unprivileged standard-user launch and a separate gateway smoke turn,
idempotent re-provisioning plus the opt-in Windows SYSTEM leg and thin override
plumbing, and finally uninstall with foreign-policy preservation.
"""

from __future__ import annotations

import base64
import json
import re
import tempfile
import time
import uuid

import pytest

from . import harness
from .conftest import mint_caller_bearer
from .harness import Command

FOREIGN_POLICY_KEY = "xMdmE2eForeignPolicy"
FOREIGN_POLICY_VALUE = "preserved-by-uninstall"


def _ps(script: str) -> Command:
    return Command(("powershell.exe", "-NoProfile", "-Command", script))


def _unix_provision_builder(host):
    return (
        harness.linux_provision_command if host.os == "linux" else harness.macos_provision_command
    )


def _unix_uninstall_builder(host):
    return (
        harness.linux_uninstall_command if host.os == "linux" else harness.macos_uninstall_command
    )


def _provision_command(host, mdm_config, *, principal=None, group=None, override_via_env=False):
    """The real OS provisioning script for this host, with the run's UG_REF."""
    if host.os == "windows":
        return harness.windows_provision_command(
            harness.REPO,
            workspace=mdm_config.workspace,
            client_id=mdm_config.provision_client_id,
            client_secret=mdm_config.provision_client_secret,
            ug_ref=mdm_config.ug_ref,
            principal=principal,
            group=group,
            override_via_env=override_via_env,
            shell=mdm_config.windows_shell,
        )
    return _unix_provision_builder(host)(
        harness.REPO,
        mdm_config.workspace,
        mdm_config.provision_client_id,
        mdm_config.provision_client_secret,
        ug_ref=mdm_config.ug_ref,
        principal=principal,
        group=group,
    )


def _normalized_policy(host) -> dict:
    """The saved workspace policy with volatile keys stripped: ``retrieved_time``
    changes on every read (managed_config.py's ``_policy_content`` drops exactly it)."""
    policy = host.read_json(host.managed_paths()["policy"])
    assert isinstance(policy, dict), "the managed run must save the workspace policy"
    return {key: value for key, value in policy.items() if key != "retrieved_time"}


def _marked_profile_counts(host) -> dict[str, harness.MarkedBlocks]:
    counts = {}
    for path in host.profile_paths():
        text = host.read_text(path)
        if text is not None:
            counts[path] = harness.count_marked_blocks(text)
    return counts


def _assert_single_marked_block(host):
    for path, counts in _marked_profile_counts(host).items():
        assert counts == harness.MarkedBlocks(1, 1), (
            f"{path} has {counts.begin} BEGIN and {counts.end} END unity-gateway markers; "
            "exactly one marked block is allowed"
        )


def _assert_no_marked_blocks(host):
    for path, counts in _marked_profile_counts(host).items():
        assert not counts.begin and not counts.end, (
            f"{path} still has {counts.begin} unity-gateway blocks after uninstall"
        )


def _foreign_key_present(host) -> bool:
    text = host.read_text(host.managed_paths()["claude_managed_settings"])
    if text is None:
        return False
    try:
        return json.loads(text).get(FOREIGN_POLICY_KEY) == FOREIGN_POLICY_VALUE
    except ValueError:
        return False


def _machine_path_entries(host) -> list[str]:
    result = host.run(
        _ps(
            "(Get-ItemProperty 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\"
            "Environment').Path"
        ),
        timeout=120,
    )
    return [entry.strip().lower() for entry in result.stdout.split(";") if entry.strip()]


def _windows_only(host):
    if host.os != "windows":
        pytest.skip("Windows-only leg; the Unix lanes cover their own scripts")


# --- Stage 1: negative input validation, before any managed-file mutation. --------------------


def test_provision_rejects_an_http_workspace(host, mdm_config):
    """Scenario: an MDM operator pastes an http:// (not https://) workspace URL into the
    provisioning parameters.
    Expected: the script refuses (Linux exit 2 before installing anything; macOS fails
    its token request; Windows throws on the URI check) and no managed or rc/profile
    file changes."""
    before = host.snapshot()
    if host.os == "windows":
        command = harness.windows_provision_command(
            harness.REPO,
            workspace="http://workspace.invalid",
            client_id=mdm_config.provision_client_id,
            client_secret=mdm_config.provision_client_secret,
        )
    else:
        command = _unix_provision_builder(host)(
            harness.REPO,
            "http://workspace.invalid",
            mdm_config.provision_client_id,
            mdm_config.provision_client_secret,
        )
    result = host.run(command, timeout=600, check=False)
    if host.os == "linux":
        assert result.returncode == 2, "linux-provision.sh must reject http:// with exit 2"
    else:
        assert result.returncode != 0
    assert host.snapshot() == before, "a rejected input must not touch any managed file"


def test_provision_rejects_principal_and_group_together(host, mdm_config):
    """Scenario: the fleet passes both the principal ($7/-Principal) and the group
    ($8/-Group) override targets at once.
    Expected: the scripts refuse before installing anything — exit 2 on Unix, a
    nonzero throw on Windows — and no managed or rc/profile file changes."""
    before = host.snapshot()
    command = _provision_command(
        host, mdm_config, principal="someone@example.com", group="some-group"
    )
    result = host.run(command, timeout=600, check=False)
    if host.os == "windows":
        assert result.returncode != 0
    else:
        assert result.returncode == 2, "the Unix scripts must reject $7 and $8 together with exit 2"
    assert host.snapshot() == before


def test_provision_rejects_an_unprivileged_standard_user(host, mdm_config, standard_user):
    """Scenario: a standard user without elevation runs the provisioning script.
    Expected: it fails (Linux exits 2 from the root check; macOS and Windows fail their
    privileged writes / administrator check) without changing any managed or rc/profile
    file. Credentials ride the standard user's private env channel, never argv."""
    before = host.snapshot()
    env = {
        "MDM_E2E_CLIENT_ID": mdm_config.provision_client_id,
        "MDM_E2E_CLIENT_SECRET": mdm_config.provision_client_secret,
    }
    if host.os == "windows":
        launch = (
            f"& powershell.exe -NoProfile -ExecutionPolicy Bypass -File "
            f'"{harness.REPO / "scripts" / "mdm" / "windows-provision.ps1"}"'
        )
        win_env = {
            "DATABRICKS_HOST": mdm_config.workspace,
            "DATABRICKS_CLIENT_ID": mdm_config.provision_client_id,
            "DATABRICKS_CLIENT_SECRET": mdm_config.provision_client_secret,
        }
        code, _ = standard_user.run(launch, env=win_env, timeout=600)
    else:
        script = (
            harness.REPO
            / "scripts"
            / "mdm"
            / ("linux-provision.sh" if host.os == "linux" else "macos-provision.sh")
        )
        launch = (
            f'bash "{script}" - - - {mdm_config.workspace} "$MDM_E2E_CLIENT_ID" '
            '"$MDM_E2E_CLIENT_SECRET"'
        )
        code, _ = standard_user.run(launch, env=env, timeout=600)
    assert code != 0
    assert host.snapshot() == before, "a rejected unprivileged run must not touch any managed file"


# --- Stage 2: foreign policy baseline + clean-slate provisioning. -----------------------------


def test_provision_installs_machine_wide(host, mdm_config, lifecycle):
    """Scenario: the MDM fleet provisions this machine with the shared read-only
    workspace's admin configuration, while the OS Claude managed settings file already
    holds a benign foreign admin key.
    Expected: the real OS provisioning script succeeds with UG_REF from the config. The
    foreign baseline exercises the real backup/restore contract (Unix managed runs
    rebuild the file from scratch and `ug revert` restores it) and the merge contract
    (Windows `--global` merges in place), asserted in the uninstall stage."""
    host.write_text(
        host.managed_paths()["claude_managed_settings"],
        json.dumps({FOREIGN_POLICY_KEY: FOREIGN_POLICY_VALUE}),
    )
    host.run(_provision_command(host, mdm_config), timeout=3600)
    lifecycle.mark("provisioned")


# --- Stage 3: shared artifacts, permissions and managed policies. -----------------------------


def test_shared_artifacts_permissions_and_managed_policies(host, mdm_config, lifecycle):
    """Scenario: a developer on this machine inspects what the fleet installed.
    Expected: the shared binaries live outside any root/SYSTEM home and resolve for
    every user; Windows records provisioned.json, exactly one HKLM PATH entry per
    shared dir and Users (RX) on the prefix; every managed file exists; each present
    rc/profile file carries exactly one marked unity-gateway block."""
    lifecycle.require("provisioned")
    if host.os == "windows":
        shared = harness.windows_shared_paths(host.windows_roots["program_files"])
        assert host.exists(shared["provisioned"]), "provisioned.json is missing"
        for binary in ("ug.exe", "databricks.exe"):
            assert host.exists(rf"{shared['bin']}\{binary}")
        for agent in ("claude", "codex"):
            assert host.exists(rf"{shared['npm']}\{agent}.cmd"), (
                f"the shared npm prefix must expose {agent}.cmd"
            )
        entries = _machine_path_entries(host)
        for name in ("bin", "node", "npm"):
            directory = shared[name].lower()
            count = entries.count(directory)
            assert count == 1, (
                f"HKLM PATH lists {shared[name]} {count} times; exactly once required"
            )
        acls = host.run(Command(("icacls.exe", shared["prefix"])), timeout=120).stdout
        assert re.search(r"Users:\(OI\)\(CI\)\(RX\)|Users:\(RX\)", acls), (
            f"standard users must hold read/execute rights on the shared prefix:\n{acls}"
        )
    else:
        for binary in ("ug", "databricks", "claude", "codex"):
            path = f"{harness.UNIX_SHARED_BIN}/{binary}"
            assert host.exists(path), f"{path} is missing"
        resolution = host.run(
            Command(("bash", "-lc", "command -v node npm")), timeout=120
        ).stdout.split()
        assert len(resolution) == 2, f"node and npm must both resolve: {resolution}"
        for path in resolution:
            assert not re.match(r"^(/root|/var/root|/home/)", path), (
                f"the shared Node.js runtime must live outside any home: {path}"
            )
    paths = host.managed_paths()
    for name in ("policy", "agents_state", "claude_managed_settings"):
        assert host.exists(paths[name]), f"managed file {paths[name]} is missing"
    _assert_single_marked_block(host)


# --- Stage 4: unprivileged standard-user launch, then a separate gateway smoke turn. ----------


def test_standard_user_launches_agents(host, mdm_config, standard_user, lifecycle):
    """Scenario: a freshly created standard user, who never ran any setup, opens a new
    interactive terminal and runs ug, claude and codex.
    Expected: in the fresh login shell (zsh -ilc on macOS, bash -ilc on Linux, the
    configured Windows shell loading the machine profile) every ``--version``
    succeeds, the claude/codex aliases/functions inject UG_SKIP_OS_SETTINGS=1, and the
    machine-wide policy is readable by the standard user."""
    lifecycle.require("provisioned")
    for tool in ("ug", "claude", "codex"):
        if host.os == "windows":
            command = f"{tool} --version"
        else:
            command = f"command -v {tool} >/dev/null && {tool} --version"
        code, output = standard_user.run(command, timeout=300)
        assert code == 0, f"`{tool} --version` failed for the standard user:\n{output}"
    # The fleet-written alias (Unix) or function (Windows) must set UG_SKIP_OS_SETTINGS=1,
    # so the user's launch never attempts machine-wide writes.
    if host.os == "windows":
        code, output = standard_user.run(
            "(Get-Command claude -CommandType Function).Definition | Out-String", timeout=120
        )
    else:
        code, output = standard_user.run("type claude", timeout=120)
    assert code == 0
    assert "UG_SKIP_OS_SETTINGS=1" in output or "UG_SKIP_OS_SETTINGS = '1'" in output, (
        f"the claude alias/function must inject UG_SKIP_OS_SETTINGS=1:\n{output}"
    )
    policy = host.managed_paths()["policy"]
    if host.os == "windows":
        readable = f"$text = Get-Content -Raw -LiteralPath '{policy}'; if ($text) {{ exit 0 }} else {{ exit 3 }}"
    else:
        readable = f"test -s {policy}"
    code, output = standard_user.run(readable, timeout=120)
    assert code == 0, f"the standard user must read the managed policy:\n{output}"
    lifecycle.mark("launched")


def test_standard_user_gateway_smoke_turns(host, mdm_config, standard_user, lifecycle):
    """Scenario: the standard user completes one real non-interactive Claude Code turn
    and one real Codex turn through the gateway, while their own user-level
    ``~/.claude/settings.json`` redirects ANTHROPIC_BASE_URL to a conflicting URL.
    Expected: both turns complete with the task answer, proving the managed policy wins
    over the user-level conflict. Requires the caller SP's credentials and skips cleanly
    (without breaking later stages) when they are not configured."""
    lifecycle.require("launched")
    if not mdm_config.caller_credentials_set:
        pytest.skip(
            "Set MDM_E2E_CALLER_CLIENT_ID+MDM_E2E_CALLER_CLIENT_SECRET (or "
            "MDM_E2E_CALLER_BEARER) to run the gateway smoke turns."
        )
    bearer = mdm_config.caller_bearer or mint_caller_bearer(mdm_config)
    token = uuid.uuid4().hex
    user_home = standard_user.home()
    conflict = {"env": {"ANTHROPIC_BASE_URL": "https://conflict.invalid"}}
    if host.os == "windows":
        host.write_text(rf"{user_home}\.claude\settings.json", json.dumps(conflict))
        seed = (
            f"New-Item -ItemType Directory -Force {user_home}\\mdm-e2e-task | Out-Null; "
            f"Set-Content {user_home}\\mdm-e2e-task\\value.txt '{token}'"
        )
        value_file = rf"{user_home}\mdm-e2e-task\value.txt"
    else:
        host.write_text(f"{user_home}/.claude/settings.json", json.dumps(conflict))
        seed = (
            f"mkdir -p {user_home}/mdm-e2e-task && "
            f"printf '%s' '{token}' > {user_home}/mdm-e2e-task/value.txt"
        )
        value_file = f"{user_home}/mdm-e2e-task/value.txt"
    standard_user.run(seed, timeout=120)
    env = {"DATABRICKS_BEARER": bearer}
    # A real non-interactive Claude Code turn; assert a completed outcome, not a banner.
    code, output = standard_user.run(
        f"claude -p 'Read {value_file} and reply with exactly its content.' --output-format json",
        env=env,
        timeout=900,
    )
    assert code == 0, f"the Claude smoke turn failed:\n{output}"
    result = json.loads(output.strip().splitlines()[-1])
    assert token in (result.get("result") or ""), f"the Claude answer misses the value: {result}"
    usage = result.get("modelUsage") or {}
    assert any((entry.get("outputTokens") or 0) > 0 for entry in usage.values()), (
        f"the Claude turn must have produced output tokens: {usage}"
    )
    # A real non-interactive Codex turn through the gateway.
    code, output = standard_user.run(
        f"codex exec --json 'Read {value_file} and reply with exactly its content.'",
        env=env,
        timeout=900,
    )
    assert code == 0, f"the Codex smoke turn failed:\n{output}"
    assert token in output, "the Codex answer misses the file value"


# --- Stage 5: idempotent re-provisioning, the Windows SYSTEM leg, thin override plumbing. ------


def test_reprovision_is_idempotent(host, mdm_config, standard_user, lifecycle):
    """Scenario: the MDM policy re-runs provisioning on an already-provisioned machine
    (policy redeploy, script drift).
    Expected: the rerun succeeds; every rc/profile still has exactly one marked block;
    Windows adds no duplicate HKLM PATH entries; the standard user still launches ug;
    the untargeted policy is unchanged."""
    lifecycle.require("provisioned")
    base_policy = _normalized_policy(host)
    host.run(_provision_command(host, mdm_config), timeout=3600)
    _assert_single_marked_block(host)
    if host.os == "windows":
        entries = _machine_path_entries(host)
        shared = harness.windows_shared_paths(host.windows_roots["program_files"])
        for name in ("bin", "node", "npm"):
            assert entries.count(shared[name].lower()) == 1, (
                f"HKLM PATH lists {shared[name]} more than once after re-provisioning"
            )
        launch = "ug --version"
    else:
        launch = "command -v ug >/dev/null && ug --version"
    code, output = standard_user.run(launch, timeout=300)
    assert code == 0, f"the standard user lost ug after re-provisioning:\n{output}"
    assert _normalized_policy(host) == base_policy, "an untargeted rerun must not change the policy"
    lifecycle.mark("reprovisioned")


def test_windows_system_context_reprovision(host, mdm_config, lifecycle):
    """Scenario (opt-in, MDM_E2E_WINDOWS_SYSTEM_CONTEXT=1): Intune re-runs the
    provisioning script from an NT AUTHORITY\\SYSTEM scheduled task, exactly as a
    device-management policy would.
    Expected: the SYSTEM-context run succeeds and leaves the managed state intact."""
    lifecycle.require("reprovisioned")
    _windows_only(host)
    if not mdm_config.windows_system_context:
        pytest.skip("Set MDM_E2E_WINDOWS_SYSTEM_CONTEXT=1 to run the SYSTEM-context leg.")
    base_policy = _normalized_policy(host)
    task = f"UnityGateway-MDM-E2E-System-{uuid.uuid4().hex[:8]}"
    wrapper = (
        "$ProgressPreference = 'SilentlyContinue'; "
        f"$env:DATABRICKS_HOST = '{mdm_config.workspace}'; "
        f"$env:DATABRICKS_CLIENT_ID = '{mdm_config.provision_client_id}'; "
        f"$env:DATABRICKS_CLIENT_SECRET = '{mdm_config.provision_client_secret}'; "
        f"$env:UG_REF = '{mdm_config.ug_ref}'; "
        f"& '{mdm_config.windows_shell}' -NoProfile -ExecutionPolicy Bypass -File "
        f"'{harness.REPO / 'scripts' / 'mdm' / 'windows-provision.ps1'}'; "
        "exit $LASTEXITCODE"
    )
    encoded = base64.b64encode(wrapper.encode()).decode()
    wrapper_path = rf"{tempfile.gettempdir()}\mdm-e2e-system.ps1"
    host.run(
        _ps(
            f"[IO.File]::WriteAllBytes('{wrapper_path}', [Convert]::FromBase64String('{encoded}')); "
            "$action = New-ScheduledTaskAction -Execute 'powershell.exe' "
            f"-Argument ('-NoProfile -ExecutionPolicy Bypass -File \"{wrapper_path}\"'); "
            "$principal = New-ScheduledTaskPrincipal -UserId 'NT AUTHORITY\\SYSTEM' "
            "-LogonType ServiceAccount -RunLevel Highest; "
            f"Register-ScheduledTask -TaskName '{task}' -Action $action -Principal $principal "
            "-Force | Out-Null; "
            f"Start-ScheduledTask -TaskName '{task}'"
        ),
        timeout=300,
    )
    try:
        deadline = time.monotonic() + 3600
        exit_code = None
        while time.monotonic() < deadline:
            state = host.run(
                _ps(
                    f"(Get-ScheduledTask -TaskName '{task}').State; "
                    f"(Get-ScheduledTaskInfo -TaskName '{task}').LastTaskResult"
                ),
                timeout=120,
                check=False,
            )
            lines = [line.strip() for line in state.stdout.splitlines() if line.strip()]
            # 267009: still running; 267011: registered but not started yet.
            if (
                lines
                and lines[0] == "Ready"
                and len(lines) > 1
                and lines[1] not in ("267009", "267011")
            ):
                exit_code = int(lines[1])
                break
            time.sleep(5)
        assert exit_code == 0, f"the SYSTEM-context provisioning exited {exit_code}"
        assert _normalized_policy(host) == base_policy
    finally:
        host.run(
            _ps(
                f"Unregister-ScheduledTask -TaskName '{task}' -Confirm:$false "
                "-ErrorAction SilentlyContinue"
            ),
            timeout=120,
            check=False,
        )


@pytest.mark.parametrize("override_kind", ["group", "principal"])
def test_override_plumbing_is_thin_and_restores(host, mdm_config, lifecycle, override_kind):
    """Scenario: the fleet resolves the coding-agent config overrides for one group
    ($8/-Group) or one principal ($7/-Principal), then re-runs an untargeted provision.
    Expected: the targeted run saves the override-resolved policy (differing from the
    base config), and the untargeted rerun restores the base policy. Deep override
    semantics live in ``e2e_cuj/``; this checks only the script plumbing, including
    Windows's UG_PRINCIPAL/UG_GROUPS env fallback."""
    lifecycle.require("reprovisioned")
    if override_kind == "group" and not mdm_config.test_group:
        pytest.skip("Set MDM_E2E_TEST_GROUP to run the group override plumbing check.")
    if override_kind == "principal" and not mdm_config.test_principal:
        pytest.skip("Set MDM_E2E_TEST_PRINCIPAL to run the principal override plumbing check.")
    target = mdm_config.test_group if override_kind == "group" else mdm_config.test_principal
    base_policy = _normalized_policy(host)
    overrides = {"group": target} if override_kind == "group" else {"principal": target}
    host.run(_provision_command(host, mdm_config, **overrides), timeout=3600)
    assert _normalized_policy(host) != base_policy, (
        f"the {override_kind} override must resolve a policy that differs from the base "
        "config; configure the shared workspace's override for this target (see README.md)"
    )
    if host.os == "windows":
        host.run(
            _provision_command(host, mdm_config, override_via_env=True, **overrides), timeout=3600
        )
        assert _normalized_policy(host) != base_policy, (
            "the UG_PRINCIPAL/UG_GROUPS env fallback must resolve the same override"
        )
    host.run(_provision_command(host, mdm_config), timeout=3600)
    assert _normalized_policy(host) == base_policy, (
        "an untargeted re-provision must restore the base policy"
    )


# --- Stage 6: uninstall and foreign-policy preservation. --------------------------------------


def _assert_uninstall_clean(host, *, prefix_removed: bool):
    """After a full uninstall: no marked rc/profile blocks, the machine policy and
    agents-state marker are gone, the ug runtime is gone, and the pre-provisioning
    foreign admin key survived. The shared prefix stays until its MDM companions
    (ownership witness, shared Node.js/npm) are removed with --remove-mdm-tools."""
    _assert_no_marked_blocks(host)
    paths = host.managed_paths()
    for name in ("policy", "agents_state"):
        assert not host.exists(paths[name]), f"{paths[name]} must be removed"
    if host.os == "windows":
        shared = harness.windows_shared_paths(host.windows_roots["program_files"])
        assert not host.exists(rf"{shared['bin']}\ug.exe"), "the shared ug.exe must be removed"
        assert not host.exists(shared["tools"]), "the uv tool directory must be removed"
        if prefix_removed:
            assert not host.exists(shared["prefix"]), (
                "the prefix must be removed with -RemoveMdmTools"
            )
        else:
            assert host.exists(shared["prefix"]), (
                "the prefix (node/npm companions) must survive until -RemoveMdmTools"
            )
    else:
        assert not host.exists(f"{harness.UNIX_SHARED_BIN}/ug"), "the shared ug must be removed"
        assert not host.exists(f"{harness.UNIX_PREFIX}/tools"), (
            "the uv tool directory must be removed"
        )
        if prefix_removed:
            assert not host.exists(harness.UNIX_PREFIX), (
                f"{harness.UNIX_PREFIX} must be removed once its MDM companions are gone"
            )
        else:
            assert host.exists(harness.UNIX_PREFIX), (
                "the shared Node.js runtime must survive until --remove-mdm-tools"
            )
    assert _foreign_key_present(host), (
        "the pre-provisioning foreign admin key must survive the uninstall"
    )


def test_uninstall_dry_run_changes_nothing(host, lifecycle):
    """Scenario: the fleet previews the uninstall before running it.
    Expected: the dry run changes nothing. (On Unix the managed run rebuilt the managed
    file from scratch, so the foreign baseline lives in ug's backups until ``ug revert``
    restores it; on Windows ``--global`` merges in place, so the key is present both
    before and after. The dry run therefore asserts no change, not where the foreign
    key currently sits.)"""
    lifecycle.require("reprovisioned")
    before = host.snapshot()
    if host.os == "windows":
        command = harness.windows_uninstall_command(harness.REPO, all_users=True, dry_run=True)
    else:
        command = _unix_uninstall_builder(host)(harness.REPO, all_users=True, dry_run=True)
    host.run(command, timeout=1800)
    assert host.snapshot() == before


def test_uninstall_all_users_preserves_foreign_policy(host, standard_user, lifecycle):
    """Scenario: the fleet uninstalls Unity Gateway for every local user.
    Expected: the marked rc/profile blocks are stripped, the shared ug and uv tools are
    removed, the machine policy and agents-state marker are gone, the pre-provisioning
    foreign admin key is restored/preserved, and the prefix's MDM companions (ownership
    witness, shared Node.js/npm) remain until --remove-mdm-tools."""
    lifecycle.require("reprovisioned")
    if host.os == "windows":
        host.run(harness.windows_uninstall_command(harness.REPO, all_users=True), timeout=3600)
    else:
        host.run(_unix_uninstall_builder(host)(harness.REPO, all_users=True), timeout=3600)
    _assert_uninstall_clean(host, prefix_removed=False)
    if host.os != "windows":
        code, _ = standard_user.run("command -v ug", timeout=120)
        assert code != 0, "ug must no longer resolve for the standard user"


def test_remove_mdm_tools_removes_prefix_and_keeps_foreign_policy(host, lifecycle):
    """Scenario: the fleet finishes the uninstall by removing the MDM companion tools.
    Expected: --remove-mdm-tools/-RemoveMdmTools removes the whole shared prefix (on
    Unix when no unrelated global npm package still needs Node) and the foreign admin
    key still survives."""
    lifecycle.require("reprovisioned")
    if host.os == "windows":
        host.run(
            harness.windows_uninstall_command(harness.REPO, all_users=True, remove_mdm_tools=True),
            timeout=3600,
        )
    else:
        host.run(
            _unix_uninstall_builder(host)(harness.REPO, all_users=True, remove_mdm_tools=True),
            timeout=3600,
        )
    _assert_uninstall_clean(host, prefix_removed=True)


def test_windows_intune_uninstall_preserves_git_and_execution_policy(host, mdm_config, lifecycle):
    """Scenario (Windows): Intune removes the deployment through the provisioning
    script's own -Uninstall path after a re-provision.
    Expected: the deployment is fully removed (the whole prefix), the shared Git
    installation and the LocalMachine execution policy are preserved, and the foreign
    admin key survives."""
    lifecycle.require("reprovisioned")
    _windows_only(host)

    def git_present() -> bool:
        return (
            host.run(
                _ps(
                    "if (Get-Command git.exe -ErrorAction SilentlyContinue) { exit 0 } else { exit 3 }"
                ),
                timeout=120,
                check=False,
            ).returncode
            == 0
        )

    git_before = git_present()
    policy_before = host.run(
        _ps("(Get-ExecutionPolicy -Scope LocalMachine).ToString()"), timeout=120
    ).stdout.strip()
    host.run(_provision_command(host, mdm_config), timeout=3600)
    host.run(harness.windows_provision_uninstall_command(harness.REPO), timeout=3600)
    _assert_uninstall_clean(host, prefix_removed=True)
    assert git_present() == git_before, "the shared Git installation must be preserved"
    policy_after = host.run(
        _ps("(Get-ExecutionPolicy -Scope LocalMachine).ToString()"), timeout=120
    ).stdout.strip()
    assert policy_after == policy_before, "the LocalMachine execution policy must be preserved"
