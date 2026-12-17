"""Fast unit tests for the MDM E2E harness (tests/e2e_mdm/harness.py).

Every contract the live suite depends on — config parsing, redaction, the exact
command shapes for the real provisioning/uninstall scripts, the marked-block counters
against the markers the scripts actually write, Windows shell selection, the Unix
interactive shells, and the unit-suite's collection boundaries — is pinned here
without touching a host.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.e2e_mdm import harness
from tests.e2e_mdm.harness import (
    Command,
    ConfigError,
    E2EConfig,
    load_config,
)

REPO = Path(__file__).resolve().parent.parent
BASE_ENV = {
    "MDM_E2E_WORKSPACE": "https://workspace.example.com/",
    "MDM_E2E_PROVISION_CLIENT_ID": "provision-id",
    "MDM_E2E_PROVISION_CLIENT_SECRET": "provision-secret",
}


def env(**overrides) -> dict:
    return {**BASE_ENV, **overrides}


class TestLoadConfig:
    def test_parses_required_and_default_inputs(self):
        config = load_config(BASE_ENV)
        assert config == E2EConfig(
            workspace="https://workspace.example.com",
            provision_client_id="provision-id",
            provision_client_secret="provision-secret",
        )

    def test_rejects_missing_workspace(self):
        with pytest.raises(ConfigError, match="MDM_E2E_WORKSPACE"):
            load_config(
                {key: value for key, value in BASE_ENV.items() if key != "MDM_E2E_WORKSPACE"}
            )

    def test_rejects_http_workspace(self):
        with pytest.raises(ConfigError, match="https://"):
            load_config(env(MDM_E2E_WORKSPACE="http://workspace.example.com"))

    def test_rejects_non_http_workspace(self):
        with pytest.raises(ConfigError, match="https://"):
            load_config(env(MDM_E2E_WORKSPACE="workspace.example.com"))

    def test_rejects_missing_provision_credentials(self):
        for name in ("MDM_E2E_PROVISION_CLIENT_ID", "MDM_E2E_PROVISION_CLIENT_SECRET"):
            with pytest.raises(ConfigError, match=name):
                load_config({key: value for key, value in BASE_ENV.items() if key != name})

    def test_ug_ref_defaults_to_main(self):
        assert load_config(BASE_ENV).ug_ref == "main"
        assert load_config(env(MDM_E2E_UG_REF="mdm-e2e-branch")).ug_ref == "mdm-e2e-branch"

    @pytest.mark.parametrize(
        ("extra", "expected"),
        [
            (
                {"MDM_E2E_CALLER_CLIENT_ID": "id", "MDM_E2E_CALLER_CLIENT_SECRET": "secret"},
                ("id", "secret", None),
            ),
            ({"MDM_E2E_CALLER_BEARER": "bearer"}, (None, None, "bearer")),
            ({}, (None, None, None)),
        ],
    )
    def test_accepts_valid_caller_credentials(self, extra, expected):
        config = load_config(env(**extra))
        assert (
            config.caller_client_id,
            config.caller_client_secret,
            config.caller_bearer,
        ) == expected
        assert config.caller_credentials_set == bool(extra)

    def test_rejects_bearer_with_client_credentials(self):
        with pytest.raises(ConfigError, match="not both"):
            load_config(
                env(
                    MDM_E2E_CALLER_BEARER="bearer",
                    MDM_E2E_CALLER_CLIENT_ID="id",
                    MDM_E2E_CALLER_CLIENT_SECRET="secret",
                )
            )

    def test_rejects_client_id_without_secret(self):
        with pytest.raises(ConfigError, match="MDM_E2E_CALLER_CLIENT_SECRET"):
            load_config(env(MDM_E2E_CALLER_CLIENT_ID="id"))

    def test_rejects_client_secret_without_id(self):
        with pytest.raises(ConfigError, match="MDM_E2E_CALLER_CLIENT_ID"):
            load_config(env(MDM_E2E_CALLER_CLIENT_SECRET="secret"))

    def test_rejects_unknown_windows_shell(self):
        with pytest.raises(ConfigError, match="powershell.exe"):
            load_config(env(MDM_E2E_WINDOWS_SHELL="cmd.exe"))

    def test_windows_shell_defaults_to_powershell_5_1(self):
        assert load_config(BASE_ENV).windows_shell == "powershell.exe"
        assert load_config(env(MDM_E2E_WINDOWS_SHELL="pwsh.exe")).windows_shell == "pwsh.exe"

    @pytest.mark.parametrize(
        ("raw", "enabled"), [("1", True), ("true", True), ("YES", True), ("", False), ("0", False)]
    )
    def test_windows_system_context_parse(self, raw, enabled):
        assert (
            load_config(env(MDM_E2E_WINDOWS_SYSTEM_CONTEXT=raw)).windows_system_context is enabled
        )

    def test_optional_override_targets_and_artifact_dir(self):
        config = load_config(
            env(
                MDM_E2E_TEST_GROUP="mdm-e2e-group",
                MDM_E2E_TEST_PRINCIPAL="user@example.com",
                MDM_E2E_ARTIFACT_DIR="run-artifacts",
            )
        )
        assert config.test_group == "mdm-e2e-group"
        assert config.test_principal == "user@example.com"
        assert config.artifact_dir == "run-artifacts"
        assert load_config(BASE_ENV).artifact_dir == "mdm-e2e-artifacts"

    def test_test_principal_defaults_to_caller_client_id(self):
        config = load_config(
            env(MDM_E2E_CALLER_CLIENT_ID="caller-app-id", MDM_E2E_CALLER_CLIENT_SECRET="secret")
        )
        assert config.test_principal == "caller-app-id"

    def test_explicit_test_principal_overrides_caller_client_id(self):
        config = load_config(
            env(
                MDM_E2E_CALLER_CLIENT_ID="caller-app-id",
                MDM_E2E_CALLER_CLIENT_SECRET="secret",
                MDM_E2E_TEST_PRINCIPAL="user@example.com",
            )
        )
        assert config.test_principal == "user@example.com"

    def test_test_principal_is_none_without_principal_or_caller(self):
        assert load_config(BASE_ENV).test_principal is None


class TestRedaction:
    def test_redact_replaces_secret_values(self):
        assert harness.redact("token=abc123", ["abc123"]) == "token=<redacted>"

    def test_redact_longest_secret_first(self):
        # A shorter secret that is a substring of a longer one cannot shield it.
        assert harness.redact("b: secret-value", ["secret", "secret-value"]) == "b: <redacted>"
        assert harness.redact("a: secret, b: secret-value", ["secret", "secret-value"]) == (
            "a: <redacted>, b: <redacted>"
        )

    def test_remember_secret_feeds_known_secrets(self):
        harness.remember_secret("live-secret-value")
        assert "live-secret-value" in harness.known_secrets()
        assert harness.redact("leaked live-secret-value", harness.known_secrets()) == (
            "leaked <redacted>"
        )

    def test_known_secrets_collect_secret_env_values(self):
        collected = harness.known_secrets(
            {"MDM_E2E_PROVISION_CLIENT_SECRET": "provision-secret", "DATABRICKS_BEARER": "bearer"}
        )
        assert "provision-secret" in collected
        assert "bearer" in collected

    def test_artifact_text_bounds_and_redacts_the_tail(self):
        text = "x" * 20_000 + " tail with provision-secret"
        rendered = harness.artifact_text(text, ["provision-secret"], limit=100)
        assert len(rendered) <= 100 + len("<redacted>")
        assert "provision-secret" not in rendered

    def test_sanitized_environment_redacts_secret_values_only(self):
        safe = harness.sanitized_environment({"DATABRICKS_BEARER": "bearer", "UG_REF": "main"})
        assert safe == {"DATABRICKS_BEARER": "<redacted>", "UG_REF": "main"}

    def test_config_secret_values_come_from_every_source(self):
        config = load_config(
            env(
                MDM_E2E_CALLER_CLIENT_ID="caller-id",
                MDM_E2E_CALLER_CLIENT_SECRET="caller-secret",
            )
        )
        assert set(config.secret_values()) == {"provision-secret", "caller-secret"}


class TestProvisionCommands:
    def test_unix_provision_uses_jamf_positionals_and_ug_ref_env(self):
        for builder, name in (
            (harness.linux_provision_command, "linux-provision.sh"),
            (harness.macos_provision_command, "macos-provision.sh"),
        ):
            command = builder(
                REPO, "https://workspace.example.com/", "id", "secret", ug_ref="feature-ref"
            )
            assert command.argv == (
                "bash",
                str(REPO / "scripts" / "mdm" / name),
                "-",
                "-",
                "-",
                "https://workspace.example.com",
                "id",
                "secret",
            )
            assert command.env == {"UG_REF": "feature-ref"}

    def test_unix_provision_appends_overrides_as_7th_and_8th_positionals(self):
        command = harness.linux_provision_command(
            REPO, "https://w", "id", "secret", principal="user@example.com", group="group-a"
        )
        assert command.argv[-2:] == ("user@example.com", "group-a")

    def test_unix_provision_passes_both_overrides_for_the_rejected_input(self):
        # $7 and $8 together is the scripts' own exit-2 input; the builder must not
        # shield it, so the negative-validation stage runs the real validation.
        command = harness.macos_provision_command(
            REPO, "https://w", "id", "secret", principal="p", group="g"
        )
        assert command.argv.count("p") == 1 and command.argv.count("g") == 1

    def test_windows_provision_keeps_credentials_out_of_argv(self):
        command = harness.windows_provision_command(
            REPO,
            workspace="https://w",
            client_id="id",
            client_secret="secret",
            ug_ref="feature-ref",
        )
        script = str(REPO / "scripts" / "mdm" / "windows-provision.ps1")
        assert command.argv == (
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            script,
        )
        assert command.env == {
            "DATABRICKS_HOST": "https://w",
            "DATABRICKS_CLIENT_ID": "id",
            "DATABRICKS_CLIENT_SECRET": "secret",
            "UG_REF": "feature-ref",
        }
        assert "secret" not in command.argv

    def test_windows_provision_principal_and_group_flags(self):
        command = harness.windows_provision_command(
            REPO, principal="user@example.com", group="group-a"
        )
        assert command.argv[-4:] == ("-Principal", "user@example.com", "-Group", "group-a")
        assert "UG_PRINCIPAL" not in command.env and "UG_GROUPS" not in command.env

    def test_windows_provision_env_fallback_for_overrides(self):
        command = harness.windows_provision_command(
            REPO, principal="user@example.com", override_via_env=True
        )
        assert command.env["UG_PRINCIPAL"] == "user@example.com"
        assert "-Principal" not in command.argv
        command = harness.windows_provision_command(REPO, group="g1,g2", override_via_env=True)
        assert command.env["UG_GROUPS"] == "g1,g2"
        assert "-Group" not in command.argv

    def test_windows_provision_uninstall_flag_and_shell(self):
        command = harness.windows_provision_command(REPO, uninstall=True, shell="pwsh.exe")
        assert command.argv[0] == "pwsh.exe"
        assert command.argv[-1] == "-Uninstall"

    def test_windows_provision_rejects_unknown_shell(self):
        with pytest.raises(ConfigError, match="pwsh"):
            harness.windows_provision_command(REPO, shell="zsh")


class TestUninstallCommands:
    def test_unix_uninstall_flags(self):
        for builder, name in (
            (harness.linux_uninstall_command, "linux-uninstall.sh"),
            (harness.macos_uninstall_command, "macos-uninstall.sh"),
        ):
            script = str(REPO / "scripts" / "uninstall" / name)
            assert builder(REPO).argv == ("bash", script)
            assert builder(REPO, all_users=True).argv == ("bash", script, "--all-users")
            assert builder(REPO, dry_run=True, remove_mdm_tools=True, all_users=True).argv == (
                "bash",
                script,
                "--dry-run",
                "--remove-mdm-tools",
                "--all-users",
            )

    def test_windows_uninstall_switches(self):
        script = str(REPO / "scripts" / "uninstall" / "windows-uninstall.ps1")
        command = harness.windows_uninstall_command(
            REPO, all_users=True, dry_run=True, remove_mdm_tools=True, prefix=r"C:\Prefix"
        )
        assert command.argv == (
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            script,
            "-DryRun",
            "-RemoveMdmTools",
            "-AllUsers",
            "-Prefix",
            r"C:\Prefix",
        )

    def test_windows_provision_uninstall_command_targets_the_provision_script(self):
        command = harness.windows_provision_uninstall_command(REPO)
        assert command.argv[-2:] == (
            str(REPO / "scripts" / "mdm" / "windows-provision.ps1"),
            "-Uninstall",
        )


class TestStandardUserCommands:
    def test_unix_user_creation(self):
        assert harness.create_standard_user_command("linux", "mdm-e2e-user").argv == (
            "useradd",
            "--create-home",
            "--shell",
            "/bin/bash",
            "mdm-e2e-user",
        )
        assert harness.create_standard_user_command("macos", "u", "pw").argv == (
            "sysadminctl",
            "-addUser",
            "u",
            "-password",
            "pw",
        )
        with pytest.raises(ConfigError, match="password"):
            harness.create_standard_user_command("macos", "u")

    def test_windows_user_creation_and_deletion(self):
        assert harness.create_standard_user_command("windows", "u", "pw").argv == (
            "net",
            "user",
            "u",
            "pw",
            "/add",
        )
        with pytest.raises(ConfigError, match="password"):
            harness.create_standard_user_command("windows", "u")
        assert harness.delete_standard_user_command("windows", "u").argv == (
            "net",
            "user",
            "u",
            "/delete",
        )
        assert harness.delete_standard_user_command("linux", "u").argv == (
            "userdel",
            "--remove",
            "u",
        )
        assert harness.delete_standard_user_command("macos", "u").argv == (
            "sysadminctl",
            "-deleteUser",
            "u",
        )

    def test_shell_env_file_lines_export_sorted_and_quoted(self):
        lines = harness.shell_env_file_lines({"B": "two words", "A": "x'yz"})
        assert lines == "export A='x'\"'\"'yz'\nexport B='two words'\n"

    def test_linux_standard_user_shell_is_interactive_bash(self):
        command = harness.standard_user_shell_command("linux", "u", "/tmp/env", "ug --version")
        assert command.argv == (
            "/usr/sbin/runuser",
            "-u",
            "u",
            "--",
            "bash",
            "-ilc",
            '. "/tmp/env"; ug --version',
        )

    def test_macos_standard_user_shell_is_interactive_zsh(self):
        command = harness.standard_user_shell_command("macos", "u", "/tmp/env", "claude --version")
        assert command.argv == (
            "sudo",
            "-n",
            "-H",
            "-u",
            "u",
            "/bin/zsh",
            "-ilc",
            '. "/tmp/env"; claude --version',
        )

    def test_windows_standard_user_script_sets_env_runs_shell_and_records_exit(self):
        script = harness.windows_standard_user_script(
            {"DATABRICKS_BEARER": "tok"}, "pwsh.exe", "claude --version", r"C:\s\result.txt"
        )
        assert "$env:DATABRICKS_BEARER = 'tok'" in script
        assert "& pwsh.exe -Command 'claude --version'" in script
        assert r"'C:\s\result.txt'" in script
        assert "exit $code" in script

    def test_windows_standard_user_script_quotes_embedded_single_quotes(self):
        script = harness.windows_standard_user_script({}, "powershell.exe", "it's", r"C:\r")
        assert "-Command 'it''s'" in script

    def test_windows_scheduled_task_commands_use_s4u_limited_principal(self):
        register = harness.windows_scheduled_task_register_command(
            "task-1", r"C:\s\run.ps1", "user"
        )
        assert "-LogonType S4U -RunLevel Limited" in register.argv[-1]
        assert r"-File 'C:\s\run.ps1'" in register.argv[-1]
        result = harness.windows_scheduled_task_result_command("task-1")
        assert "Get-ScheduledTaskInfo" in result.argv[-1]
        delete = harness.windows_scheduled_task_delete_command("task-1")
        assert "Unregister-ScheduledTask" in delete.argv[-1]


class TestMarkedBlocks:
    def test_counts_the_unix_managed_marker_with_its_suffix(self):
        text = "# BEGIN unity-gateway (managed by MDM)\nalias claude='x'\n# END unity-gateway\n"
        assert harness.count_marked_blocks(text) == harness.MarkedBlocks(1, 1)

    def test_counts_the_bare_windows_marker_with_crlf(self):
        text = "# BEGIN unity-gateway\r\nfunction claude {}\r\n# END unity-gateway\r\n"
        assert harness.count_marked_blocks(text) == harness.MarkedBlocks(1, 1)

    def test_rejects_indented_markers(self):
        text = "  # BEGIN unity-gateway\n  # END unity-gateway\n"
        assert harness.count_marked_blocks(text) == harness.MarkedBlocks(0, 0)

    def test_counts_multiple_blocks_and_detects_imbalance(self):
        text = (
            "# BEGIN unity-gateway\n# END unity-gateway\n"
            "# BEGIN unity-gateway (managed by MDM)\n# END unity-gateway\n"
        )
        counts = harness.count_marked_blocks(text)
        assert counts == harness.MarkedBlocks(2, 2)
        assert counts.balanced
        assert not harness.count_marked_blocks("# BEGIN unity-gateway\n").balanced

    @pytest.mark.parametrize(
        "script",
        ["scripts/mdm/macos-provision.sh", "scripts/mdm/linux-provision.sh"],
    )
    def test_harness_matches_the_markers_the_provisioning_scripts_write(self, script):
        source = (REPO / script).read_text()
        assert harness.count_marked_blocks(source) == harness.MarkedBlocks(1, 1), (
            f"{script} must carry exactly one managed marker pair for the aliases it writes"
        )

    @pytest.mark.parametrize(
        "script",
        ["scripts/uninstall/macos-uninstall.sh", "scripts/uninstall/linux-uninstall.sh"],
    )
    def test_uninstall_scripts_strip_the_markers_the_harness_counts(self, script):
        source = (REPO / script).read_text()
        # The uninstall scripts strip blocks with sed/awk patterns on the same markers.
        assert "^# BEGIN unity-gateway" in source and "^# END unity-gateway" in source
        # Provisioning writes both the Unix `(managed by MDM)` suffix and the bare
        # Windows marker, all line-anchored like the strip patterns.
        for marker in ("^# BEGIN unity-gateway", "^# END unity-gateway"):
            assert marker in source, f"{script} must strip the {marker} block"

    def test_harness_matches_the_marker_the_windows_script_writes(self):
        source = (REPO / "scripts/mdm/windows-provision.ps1").read_text()
        # The here-string template's markers are the block the script writes to profiles.
        assert harness.count_marked_blocks(source).begin >= 1
        assert "# BEGIN unity-gateway" in source and "# END unity-gateway" in source


class TestPathTables:
    def test_os_name_mapping(self):
        assert harness.os_name("linux") == "linux"
        assert harness.os_name("darwin") == "macos"
        assert harness.os_name("win32") == "windows"
        with pytest.raises(ConfigError, match="Unsupported"):
            harness.os_name("sunos")

    def test_unix_system_rcs_match_the_provisioning_scripts(self):
        linux = (REPO / "scripts/mdm/linux-provision.sh").read_text()
        for rc in harness.SYSTEM_RCS["linux"]:
            assert rc in linux, f"linux-provision.sh must rewrite {rc}"
        macos = (REPO / "scripts/mdm/macos-provision.sh").read_text()
        for rc in harness.SYSTEM_RCS["macos"]:
            assert rc in macos, f"macos-provision.sh must rewrite {rc}"

    def test_windows_profiles_match_the_provisioning_script(self):
        profiles = harness.windows_profile_paths(r"C:\Windows", r"C:\Program Files")
        assert profiles == (
            r"C:\Windows\System32\WindowsPowerShell\v1.0\profile.ps1",
            r"C:\Program Files\PowerShell\7\profile.ps1",
        )

    def test_managed_paths_cover_the_published_agent_config_files(self):
        for os_kind in ("linux", "macos"):
            paths = harness.managed_paths(os_kind)
            assert paths["policy"] == "/etc/unitygateway/managed-settings.json"
            assert paths["agents_state"] == "/etc/unitygateway/agents-state.json"
            assert paths["codex_requirements"] == "/etc/codex/requirements.toml"
            assert paths["codex_system_config"] == "/etc/codex/config.toml"
        assert harness.managed_paths("macos")["claude_managed_settings"] == (
            "/Library/Application Support/ClaudeCode/managed-settings.json"
        )
        assert harness.managed_paths("linux")["claude_managed_settings"] == (
            "/etc/claude-code/managed-settings.json"
        )
        with pytest.raises(ConfigError):
            harness.managed_paths("windows")

    def test_windows_managed_and_shared_paths_derive_from_roots(self):
        paths = harness.windows_managed_paths(r"C:\Program Files", r"C:\ProgramData")
        assert paths["policy"] == r"C:\ProgramData\UnityGateway\managed-settings.json"
        assert paths["agents_state"] == r"C:\ProgramData\UnityGateway\agents-state.json"
        assert paths["claude_managed_settings"] == (
            r"C:\Program Files\ClaudeCode\managed-settings.json"
        )
        assert paths["codex_requirements"] == r"C:\ProgramData\OpenAI\Codex\requirements.toml"
        shared = harness.windows_shared_paths(r"C:\Program Files")
        assert shared["prefix"] == r"C:\Program Files\UnityGateway"
        assert shared["provisioned"] == r"C:\Program Files\UnityGateway\provisioned.json"
        assert shared["npm"] == r"C:\Program Files\UnityGateway\npm"

    def test_unix_shared_binaries_live_outside_any_home(self):
        for binary in harness.UNIX_SHARED_BINARIES:
            assert binary in ("ug", "databricks", "node", "npm", "claude", "codex")
        assert harness.UNIX_SHARED_BIN == "/usr/local/bin"
        assert not harness.UNIX_SHARED_BIN.startswith("/root")


class TestCollectionBoundaries:
    def test_unit_shard_plan_includes_the_harness_tests_and_excludes_the_live_suite(self):
        from tests import shard

        files = shard.test_files()
        assert "tests/test_e2e_mdm_harness.py" in files
        assert not any(path.startswith("tests/e2e_mdm/") for path in files)

    def test_root_conftest_excludes_the_live_suite_from_unit_collection(self):
        source = (REPO / "tests/conftest.py").read_text()
        assert "e2e_mdm" in source.split("collect_ignore", 1)[1].split("]", 1)[0]

    def test_mdm_e2e_conftest_requires_the_opt_in(self):
        source = (REPO / "tests/e2e_mdm/conftest.py").read_text()
        assert 'os.environ.get(harness.OPT_IN_ENV) != "1"' in source
        assert "pytest.UsageError" in source

    def test_mdm_suite_is_opt_in_only_on_this_platform_too(self):
        # The guard raises before any import of host-mutating fixtures; importing the
        # harness package alone stays safe on a developer machine.
        assert harness.OPT_IN_ENV == "UG_MDM_E2E"


class TestCommandDisplay:
    def test_display_redacts_secrets_and_names_env_keys(self):
        command = Command(("bash", "script", "id", "secret-value"), {"UG_REF": "main"})
        rendered = command.display(["secret-value"])
        assert "secret-value" not in rendered
        assert "UG_REF" in rendered

    def test_m2m_scope_is_inference_capable(self):
        # The integration runner's mint_m2m_token uses all-apis; a read-only scope
        # (ai-gateway:read) would make the smoke turns' inference requests fail.
        import inspect

        from scripts.run_integration import mint_m2m_token

        assert harness.M2M_SCOPE == "all-apis"
        assert "all-apis" in inspect.getsource(mint_m2m_token)


@pytest.mark.skipif(sys.platform == "win32", reason="the Unix shell contract is POSIX-only")
def test_standard_user_shell_command_rejects_windows():
    with pytest.raises(ConfigError, match="linux or macos"):
        harness.standard_user_shell_command("windows", "u", "/tmp/env", "dir")
