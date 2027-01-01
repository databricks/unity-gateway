"""Component coverage of ug cloud transport and lifecycle; does not claim live inference.

The fake CLI and remote below model the Databricks CLI's documented `sandbox` output and OpenSSH
argv handling. Assertions check what the user or the Sandbox would observe, not call counts.
"""

import contextlib
import hashlib
import itertools
import json
import os
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rich.panel import Panel
from typer.testing import CliRunner

from ucode import cloud, cloud_compat, cloud_probe, cloud_remote, cloud_saved, cloud_version, ui
from ucode import managed_config as managed_config_mod
from ucode.constants import UG_FORCE_AGENT_CONFIG_ENV_VAR
from ucode.managed_files import OS

SSH = "/usr/bin/ssh"
SANDBOX_ALIAS = "5f2c1a9e" * 8
# `ssh -G` prints an absolute local path; a POSIX-looking one is relative on a Windows runner.
IDENTITY_FILE = Path("/home/u/.ssh/sandbox/id_ed25519").absolute()
# Matches real `ssh -G` output for the CLI's settings: booleans print as true/false, and no
# controlpath line appears once the CLI sets ControlPath=none.
G_CONFIG = f"""user sandbox-agent
hostname sandbox-{SANDBOX_ALIAS}
port 22
identityfile {IDENTITY_FILE}
userknownhostsfile /home/u/.ssh/sandbox/known_hosts
hostkeyalias sandbox-{SANDBOX_ALIAS}
proxycommand databricks sandbox ssh test-sbx --proxy --profile test
stricthostkeychecking true
connecttimeout 900
"""
MODERN_PAYLOAD = {
    "protocol": 1,
    "version": "0.2.1",
    "executable": "/usr/local/bin/ug",
    "python_executable": "/usr/bin/python3",
    "quiet_startup": True,
    "credential_available": True,
    "configured": True,
    "workspace": "https://test.cloud.databricks.com",
    "profile": "DEFAULT",
    "use_pat": True,
}

# ug cloud refuses Windows hosts; these exercise the Sandbox-side probe ($HOME, ~/.databrickscfg),
# POSIX signal delivery, and terminal line handling, which only run on Linux and macOS.
_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="ug cloud is Linux/macOS only")
_LINUX_ONLY = pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux Sandbox /proc")


WORKSPACE = MODERN_PAYLOAD["workspace"]


def _ok(stdout: str = "", returncode: int = 0, stderr: str = ""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def coding_agent_config(
    *, update_time: str = "2026-12-01T09:00:00Z", agents=("CODING_AGENT_CLAUDE_CODE",)
) -> dict:
    """A CodingAgentConfig in the wire shape the workspace listing returns."""
    return {
        "update_time": update_time,
        "enabled_agents": [{"agent": agent, "config": {}} for agent in agents],
    }


def receipt_for(raw: dict) -> dict:
    """The receipt the workspace policy produces. The Sandbox reports the same one when it matches."""
    return managed_config_mod.policy_receipt(
        WORKSPACE, managed_config_mod.normalize_managed_config(raw)
    )


def remote_receipt(**overrides) -> dict:
    """A receipt as the Sandbox's ug reports it, for a configuration that is not this machine's."""
    return {
        "workspace": WORKSPACE,
        "update_time": "2026-11-01T00:00:00Z",
        "sha": "0123456789ab",
        "source": "machine",
    } | overrides


def plain(text: str) -> str:
    """Terminal output with wrapping collapsed, so assertions read sentences, not line breaks."""
    return " ".join(text.split())


class FakeCloud:
    """Fake Databricks CLI, OpenSSH and remote ug. Records what would reach the Sandbox."""

    def __init__(self, monkeypatch, tmp_path):
        self.rows: list[dict] | None = [{"name": "sandboxes/existing"}]
        self.deleted: list[str] = []
        self.started: list[str] = []
        self.bookmarks: dict[str, dict] = {}
        self.created_names: list[str] = []
        self.created_images: list[str | None] = []
        self.created_persistence: list[bool] = []
        self.api_gets: list[str] = []
        # States a GET of the new Sandbox returns in turn, when its create reply is not Running.
        self.sandbox_states: list[str] = []
        # "ERROR" in sandbox_states makes that GET fail; remote commands seen at each poll.
        self.commands_at_poll: list[int] = []
        # Exceptions the next create calls raise, in order, before any Sandbox exists.
        self.create_failures: list[Exception] = []
        self.child_commands: list[str] = []
        self.probe_commands: list[str] = []
        self.configure_commands: list[str] = []
        self.probe = dict(MODERN_PAYLOAD)
        self.probe_after_configure: dict | None = None
        self.legacy_image = False
        self.image_ug_missing = False
        self.child_returncode = 0
        self.child_stdin = "not run"
        self.on_child = None
        self.on_probe = None
        self.on_delete = None
        self.on_list = None
        self.credentials_missing = False
        # Remote transcript files, keyed by the exact `<session-id>.jsonl` name ug searches for.
        self.transcripts: dict[str, str] = {}
        self.find_names: list[str] = []
        self.exec_argv: list[str] | None = None
        # The spawned interactive ssh session, which replaces the exec handoff.
        self.session_argv: list[str] | None = None
        self.session_returncode = 0
        self.session_wait_raises: BaseException | None = None
        self.session_terminated = False
        self.terminal_states: dict[str, str] = {}
        self.terminal_sandboxes: dict[str, tuple[str, ...]] = {}
        self.terminal_metadata: dict[str, str] = {}
        self.probed_sandboxes: list[str] = []
        self.login_banner = ""
        self.terminal_status = _ok("ended\n")
        self.state: dict = {}
        # The ug that `ug cloud` installs under ~/.local/bin, the install marker beside it, and
        # what reached the Sandbox. The image's own ug is `probe` (or the legacy image).
        self.managed: dict | None = None
        self.marker: dict | None = None
        self.remote_commands: list[str] = []
        self.install_commands: list[str] = []
        self.uploads: dict[str, bytes] = {}
        self.install_error: str | None = None
        self.installed_version: str | None = None  # Overrides what a successful install reports.
        self.upload_corrupts = False
        # The workspace's listing for this machine's identity; None means no managed config.
        self.local_listing: list[dict] = []

        monkeypatch.setattr(managed_config_mod, "get_databricks_token", lambda *_a: "token")
        monkeypatch.setattr(
            managed_config_mod,
            "fetch_databricks_token_without_reauth",
            lambda *_a: "token",
        )
        monkeypatch.setattr(
            managed_config_mod,
            "resolve_managed_coding_agent_config",
            lambda *_a, **_kw: (None, "HTTP 404 Not Found"),
        )
        monkeypatch.setattr(
            managed_config_mod,
            "fetch_managed_coding_agent_configs",
            lambda *_a, **_kw: (list(self.local_listing), None),
        )
        # The existing scenarios model the image's own ug; the managed-ug scenarios opt in.
        monkeypatch.setenv(cloud_version.ENV_VAR, "image")
        monkeypatch.setattr(cloud, "SESSION_DIR", tmp_path / "sessions")
        # cloud.py binds APP_DIR at import, so the test state dir does not reach its run logs.
        monkeypatch.setattr(cloud, "CLOUD_LOG_DIR", tmp_path / "cloud-logs")
        monkeypatch.setattr(cloud, "load_state", lambda: self.state)
        monkeypatch.setattr(cloud.shutil, "which", lambda name: SSH if name == "ssh" else None)
        monkeypatch.setattr(cloud, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(
            cloud,
            "list_profile_entries",
            lambda: [{"name": "test", "host": "https://test.cloud.databricks.com"}],
        )
        monkeypatch.setattr(cloud, "apply_environment", lambda _t: None)
        monkeypatch.setattr(cloud, "ensure_cli", lambda: None)
        monkeypatch.setattr(cloud, "run", self.run)
        monkeypatch.setattr(cloud, "create_sandbox", self.create)
        monkeypatch.setattr(cloud, "popen", self.spawn_session)
        monkeypatch.setattr(cloud, "exec_or_spawn", self.exec)
        monkeypatch.setattr(cloud, "_checked_clis", set())

    def create(self, t, name, *, persistent):
        self.created_names.append(name)
        self.created_images.append(t.image_uri)
        self.created_persistence.append(persistent)
        if self.create_failures:
            raise self.create_failures.pop(0)
        self.rows = (self.rows or []) + [{"name": "sandboxes/test-sbx", "display_name": name}]
        return json.dumps(
            {
                "name": "sandboxes/test-sbx",
                "display_name": name,
                "status": {"state": "SANDBOX_STATE_RUNNING"},
            }
        )

    def exec(self, argv):
        self.exec_argv = argv

    def spawn_session(self, argv, **kwargs):
        self.session_argv = argv
        if match := re.search(r"ug-cloud-([0-9a-f]{32}).*?@ug_cloud ([0-9a-f]+)", argv[-1], re.S):
            self.terminal_metadata[match[1]] = match[2]

        def wait():
            if self.session_wait_raises is not None:
                exc, self.session_wait_raises = self.session_wait_raises, None
                raise exc
            return self.session_returncode

        return SimpleNamespace(
            wait=wait, terminate=lambda: setattr(self, "session_terminated", True)
        )

    def run(self, args, **kwargs):
        if args[0] == "databricks":
            return self._cli(args)
        assert args[0] == SSH, args
        command = args[-1]
        self.remote_commands.append(command)
        if command == "bash -s":
            launch = kwargs["stdin"].read().decode()
            self.child_commands.append(launch)
            if match := re.search(r"ug-cloud-([0-9a-f]{32}).*?@ug_cloud ([0-9a-f]+)", launch, re.S):
                self.terminal_metadata[match[1]] = match[2]
            return _ok(returncode=self.child_returncode)
        if "list-panes" in command:
            sid = args[-2].split("@sandbox-")[1]
            self.probed_sandboxes.append(sid)
            lines = []
            for terminal, state in self.terminal_states.items():
                if sid not in self.terminal_sandboxes.get(terminal, ("existing",)):
                    continue
                metadata = self.terminal_metadata.get(terminal, "")
                fields = state.split(":", 2)
                if len(fields) != 3:
                    return _ok(state)
                name, attached, title = fields
                lines.append(f"{terminal}:{name}:{attached}:123:{metadata}:{title}\n")
            return _ok(self.login_banner + "".join(lines) + "UG-DISCOVERY-COMPLETE\n")
        if "has-session" in command:
            return self.terminal_status
        if "UG_VERSION=" in command:
            return self._managed_state()
        if "sha256sum -c" in command:
            return self._upload(command, kwargs.get("stdin"))
        if "uv tool install" in command:
            return self._install(command)
        if "ug-origin.json" in command and "printf" in command:
            self.marker = json.loads(shlex.split(shlex.split(command)[2])[-3])
            return _ok()
        if "cloud-probe" in command or "python3" in command and "credential_available" in command:
            return self._probe(command)
        if "ug configure" in command or "'configure'" in command or " configure " in command:
            self.configure_commands.append(command)
            if self.probe_after_configure is not None:
                self.probe = self.probe_after_configure
            return _ok()
        if "find " in command:
            # Only the exact saved `<session>.jsonl` exists remotely, as on a real Sandbox.
            parts = shlex.split(shlex.split(command)[2])
            name = parts[parts.index("-name") + 1]
            self.find_names.append(name)
            return _ok(self.transcripts.get(name, ""))
        if "mkdir -p -- " in command:
            self.child_commands.append(command)
            self.child_stdin = kwargs.get("stdin")
            if self.on_child:
                self.on_child()
            return _ok(returncode=self.child_returncode)
        return _ok()

    def _managed_state(self):
        if self.managed is None:
            return _ok("UG_VERSION=\n")
        marker = json.dumps(self.marker) if self.marker is not None else ""
        return _ok(f"UG_VERSION={self.managed['version']}\n{marker}\n")

    def _upload(self, command, stdin):
        script = shlex.split(command)[2]
        name = re.search(r'/ug-cloud"/(\S+\.whl)\.part', script)[1]
        expected = re.search(r"printf '%s  %s\\n' ([0-9a-f]{64}) ", script)[1]
        data = stdin.read() + (b"x" if self.upload_corrupts else b"")
        if hashlib.sha256(data).hexdigest() != expected:
            return _ok(returncode=1, stderr="sha256sum: WARNING: 1 computed checksum did NOT match")
        self.uploads[name] = data
        return _ok()

    def _install(self, command):
        script = shlex.split(command)[2]
        self.install_commands.append(script)
        self.marker = None  # The script removes the old marker before installing.
        if self.install_error:
            return _ok(returncode=1, stderr=self.install_error)
        target = shlex.split(script.split("--reinstall-package unity-gateway ", 1)[1])[0]
        if target.endswith(".whl"):
            version = re.search(r"unity_gateway-(.+?)-py3", target)[1]
        else:
            ref = target.rsplit("@", 1)[1]
            if re.fullmatch(r"v\d+\.\d+\.\d+", ref):
                version = ref.removeprefix("v")
            elif re.fullmatch(r"[0-9a-f]{40}", ref):
                version = f"0.2.1+999.g{ref[:8]}"
            else:
                version = "0.2.1+999.gabcdef12"  # A branch or tag resolves to some commit.
        version = self.installed_version or version
        self.managed = {"version": version}
        return _ok(f"{version}\n")

    def _probe(self, command):
        self.probe_commands.append(command)
        if self.on_probe:
            self.on_probe()
        if self.managed is not None and cloud_version.STRIP_MANAGED_PATH not in command:
            # ~/.local/bin holds a managed ug and a login shell's ~/.profile puts it on PATH, so a
            # probe that neither prepends nor strips the directory runs the managed ug, which
            # speaks the current probe protocol.
            payload = dict(
                self.probe,
                protocol=2,
                saved_sessions=True,
                wrapper_saved_sessions=True,
                version=self.managed["version"],
                executable="/home/sandbox-agent/.local/bin/ug",
            )
            payload["credential_available"] = not self.credentials_missing
            return _ok(json.dumps(payload))
        if self.image_ug_missing and "cloud-probe" in command:
            # The image-mode probe's own guard: no ug on the image's PATH.
            return _ok(returncode=127, stderr="Sandbox image must provide ug on PATH.\n")
        if self.legacy_image and "cloud-probe" in command:
            return _ok(returncode=2, stderr="Error: No such command 'cloud-probe'.\n")
        if self.legacy_image:
            return _ok(
                json.dumps(
                    {
                        "credential_available": not self.credentials_missing,
                        "configured": self.probe.get("configured", False),
                        "workspace": self.probe.get("workspace"),
                        "profile": self.probe.get("profile"),
                        # The legacy compatibility probe reports the image ug's own version.
                        "version": "0.2.0",
                    }
                )
            )
        payload = dict(self.probe)
        payload["credential_available"] = not self.credentials_missing
        return _ok(json.dumps(payload))

    def _cli(self, args):
        if args[1:3] == ["current-user", "me"]:
            return _ok(json.dumps({"userName": "test@example.org"}))
        if args[1:3] == ["workspace", "list"]:
            return _ok(
                json.dumps(
                    [
                        {"object_type": "FILE", "path": path, "size": len(json.dumps(row))}
                        for path, row in self.bookmarks.items()
                        if path.startswith(args[3] + "/")
                    ]
                )
            )
        if args[1:3] == ["workspace", "export"]:
            return _ok(json.dumps(self.bookmarks[args[3]]))
        if args[1:3] == ["sandbox", "start"]:
            self.started.append(args[3])
            return _ok()
        if "--version" in args:
            return _ok("Databricks CLI v1.31.0\n")
        if args[-1] == "-G":
            if self.terminal_states:
                return _ok(G_CONFIG.replace(SANDBOX_ALIAS, args[3], 1))
            return _ok(G_CONFIG)
        if args[1:3] == ["api", "get"]:
            self.api_gets.append(args[3])
            self.commands_at_poll.append(len(self.remote_commands))
            state = self.sandbox_states.pop(0)
            if state == "ERROR":
                return _ok(returncode=1, stderr="Error: temporary failure")
            return _ok(json.dumps({"status": {"state": state}}))
        sub = args[args.index("sandbox") + 1]
        if sub == "list":
            if self.on_list:
                self.on_list()
            return _ok(json.dumps(self.rows) if self.rows else "null")
        if sub == "delete":
            if self.on_delete:
                self.on_delete()
            self.deleted.append(args[args.index("delete") + 1])
            return _ok()
        raise AssertionError(f"unexpected databricks call: {args}")

    def target(self, sandbox=None, directory="/home/sandbox-agent/project"):
        return cloud.Target("https://test.cloud.databricks.com", "test", sandbox, directory)


@pytest.fixture
def fake(monkeypatch, tmp_path):
    # ug cloud refuses Windows hosts; these tests exercise the Linux/macOS launcher on every runner.
    monkeypatch.setattr(cloud, "current_os", lambda: OS.LINUX)
    return FakeCloud(monkeypatch, tmp_path)


def interactive(monkeypatch, value=True):
    monkeypatch.setattr(cloud, "_terminal_attached", lambda: value)


# Plain, wide help and error output, whatever the runner's terminal settings are.
_PLAIN_TERMINAL = {"COLUMNS": "200", "NO_COLOR": "1", "TERM": "dumb", "FORCE_COLOR": None}


def invoke(*args, input=None):
    return CliRunner().invoke(cloud.app, list(args), env=_PLAIN_TERMINAL, input=input)


def remote_argv(command: str) -> list[str]:
    """The argv the remote shell runs for a launch command: `bash -lc <script>` then the words."""
    script = shlex.split(command)[2]
    return shlex.split(script.split(" && exec ", 1)[1])


def fake_endpoint(command=None, *, tty=False):
    endpoint = cloud.SSHEndpoint(
        ssh=SSH,
        user="sandbox-agent",
        hostname="sandbox-x",
        port="22",
        identity="/keys/id",
        options=(),
    )
    return endpoint.argv(command, tty=tty)


# Transport: what OpenSSH and the remote shell actually do with the command.


def test_remote_command_survives_openssh_word_join(tmp_path):
    """Scenario: prompt with spaces, quotes, $ and a newline reaches the remote ug intact.

    OpenSSH joins its remote argv with spaces and the remote shell splits it again. The launcher
    sends one quoted command, so simulate that join and run the result in a shell.
    """
    recorded = tmp_path / "argv.json"
    fake_ug = tmp_path / "ug"
    fake_ug.write_text(
        f"#!{sys.executable} -I\n"
        "import json, os, sys\n"
        f"open({str(recorded)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:],"
        " 'quiet': os.environ.get('UCODE_QUIET_STARTUP'),"
        " 'guard': os.environ.get('_UCODE_DISPATCH_ACTIVE')}))\n"
    )
    fake_ug.chmod(0o755)
    prompt = "Say \"hi\" $HOME; echo 'x' && rm -rf /nope\nnext"
    project = tmp_path / "my project"
    t = cloud.Target("https://test.cloud.databricks.com", None, None, str(project))
    command = cloud.remote_command(
        t, cloud.modern_launch_argv("claude", ["-p", prompt], t.host, str(fake_ug))
    )
    argv = fake_endpoint(command)
    joined = " ".join(argv[argv.index("sandbox-agent@sandbox-x") + 1 :])
    env = {**os.environ, "HOME": str(tmp_path)}
    result = subprocess.run(
        ["sh", "-c", joined], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    got = json.loads(recorded.read_text())
    assert got == {
        "argv": ["claude", "--workspace", t.host, "-p", prompt],
        "quiet": "1",
        "guard": "1",
    }
    assert project.is_dir()


def test_ssh_endpoint_keeps_cli_routing_and_host_key_policy(fake):
    endpoint = cloud.ssh_endpoint(fake.target(), "test-sbx")
    argv = endpoint.argv("true", tty=False)
    assert endpoint.user == "sandbox-agent"
    # The tunnel's stderr goes to this run's log, so only ssh's own output reaches the terminal.
    proxy = endpoint.settings["ProxyCommand"]
    assert proxy.startswith("databricks sandbox ssh test-sbx --proxy --profile test 2>>")
    assert endpoint.log is not None and endpoint.log.parent == cloud.CLOUD_LOG_DIR
    assert f"ProxyCommand={proxy}" in argv
    assert "StrictHostKeyChecking=yes" in argv
    assert f"HostKeyAlias=sandbox-{SANDBOX_ALIAS}" in argv
    assert "UserKnownHostsFile=/home/u/.ssh/sandbox/known_hosts" in argv
    assert "ConnectTimeout=900" in argv
    assert "accept-new" not in " ".join(argv)
    assert argv[-2] == "sandbox-agent@sandbox-" + SANDBOX_ALIAS
    assert argv[-1] == "true"


def test_direct_ssh_never_uses_multiplexing(fake):
    """S2: `-G` prints no controlpath once the CLI sets ControlPath=none, so ug must force it."""
    endpoint = cloud.ssh_endpoint(fake.target(), "test-sbx")
    argv = endpoint.argv("true", tty=False)
    assert "ControlPath=none" in argv
    assert "ControlMaster=no" in argv
    assert "controlpath" not in " ".join(endpoint.settings)


def test_ssh_endpoint_passes_known_hosts_value_through_as_the_cli_set_it(fake, monkeypatch):
    """S3: -G prints the value unquoted; a space inside a path must not be split or lost."""
    config = G_CONFIG.replace(
        "userknownhostsfile /home/u/.ssh/sandbox/known_hosts",
        "userknownhostsfile /home/rohit a/.ssh/sandbox/known_hosts /home/u/.ssh/other",
    )
    monkeypatch.setattr(cloud, "checked", lambda t, args, **kwargs: config)
    endpoint = cloud.ssh_endpoint(fake.target(), "test-sbx")
    argv = endpoint.argv("true", tty=False)
    assert "UserKnownHostsFile=/home/rohit a/.ssh/sandbox/known_hosts /home/u/.ssh/other" in argv


@pytest.mark.parametrize("missing", ["proxycommand", "hostkeyalias", "userknownhostsfile"])
def test_ssh_endpoint_fails_closed_without_the_cli_host_key_settings(fake, monkeypatch, missing):
    """S3: without the CLI's proxy and host-key pin, connecting would weaken the check."""
    config = "\n".join(line for line in G_CONFIG.splitlines() if not line.startswith(missing + " "))
    monkeypatch.setattr(cloud, "checked", lambda t, args, **kwargs: config)
    with pytest.raises(RuntimeError, match="keeps host-key checking strict"):
        cloud.ssh_endpoint(fake.target(), "test-sbx")


@pytest.mark.parametrize(
    "replacement",
    [
        ("hostname", "bad host;name"),
        ("identityfile", "relative/key"),
        ("user", "sandbox agent"),
        ("port", "ssh"),
    ],
)
def test_ssh_endpoint_rejects_unexpected_settings(fake, monkeypatch, replacement):
    key, value = replacement
    lines = [
        f"{k} {value}" if k == key else line
        for line in G_CONFIG.splitlines()
        for k in [line.split(" ", 1)[0]]
    ]
    monkeypatch.setattr(cloud, "checked", lambda t, args, **kwargs: "\n".join(lines))
    with pytest.raises(RuntimeError, match="Could not resolve Sandbox SSH settings"):
        cloud.ssh_endpoint(fake.target(), "test-sbx")


def test_host_key_change_explains_strict_checking_guidance(fake, monkeypatch):
    endpoint = cloud.ssh_endpoint(fake.target(), "test-sbx")

    def changed(args, **kwargs):
        return _ok(
            returncode=255,
            stderr="@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@\n",
        )

    monkeypatch.setattr(cloud, "run", changed)
    with pytest.raises(RuntimeError, match="did not connect") as error:
        cloud.remote_checked(fake.target(), endpoint, "true")
    assert "strict" in str(error.value)
    assert f"sandbox-{SANDBOX_ALIAS}" in str(error.value)


def test_remote_command_quotes_directory_and_keeps_tty_environment(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("TERM_PROGRAM", "test; $(touch /tmp/nope)")
    monkeypatch.setenv("SECRET_TOKEN", "must-not-transfer")
    monkeypatch.setattr(cloud.shutil, "get_terminal_size", lambda _: (100, 30))
    t = cloud.Target("https://test.cloud.databricks.com", None, None, "/tmp/a; touch nope")
    command = cloud.remote_command(
        t, cloud.modern_launch_argv("claude", [], t.host, "/usr/local/bin/ug"), tty=True
    )
    assert "must-not-transfer" not in command
    outer = shlex.split(command)
    assert outer[:2] == ["bash", "-lc"]
    script = outer[2]
    assert script.startswith("mkdir -p -- '/tmp/a; touch nope' && cd -- '/tmp/a; touch nope' && ")
    assert "term=xterm-256color" in script
    assert "TERM_PROGRAM=test; $(touch /tmp/nope)" in script
    assert "stty rows 30 cols 100" in script
    assert "UCODE_QUIET_STARTUP=1" in script


def test_terminal_type_fallback(monkeypatch):
    monkeypatch.delenv("TERM", raising=False)
    t = cloud.Target("https://test.cloud.databricks.com", None, None, "/tmp/project")
    command = cloud.remote_command(
        t, cloud.modern_launch_argv("claude", [], t.host, "/usr/local/bin/ug"), tty=True
    )
    assert "term=xterm-256color" in command


@_POSIX_ONLY
def test_tunnel_stderr_is_redirected_into_the_run_log_by_the_shell(tmp_path):
    """Scenario: the CLI tunnel's progress lines land in the run log, and its stdout still flows."""
    tunnel = tmp_path / "bin dir" / "tunnel"
    tunnel.parent.mkdir()
    tunnel.write_text(
        f"#!{sys.executable} -I\n"
        "import sys\n"
        "sys.stderr.write('Waiting for sandboxes/x to be running...\\n')\n"
        "print('tunnel-bytes')\n"
    )
    tunnel.chmod(0o755)
    log = tmp_path / "logs dir" / "run%.log"
    log.parent.mkdir()
    log.touch()
    command = cloud._log_proxy_stderr(f"{shlex.quote(str(tunnel))} --proxy", log)
    # OpenSSH expands % tokens in the whole ProxyCommand, so ssh's expansion is simulated here.
    result = subprocess.run(
        ["sh", "-c", "exec " + command.replace("%%", "%")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "tunnel-bytes\n"
    assert "Waiting for sandboxes" not in result.stderr
    assert "Waiting for sandboxes" in log.read_text()


@pytest.mark.parametrize(
    "command", ["tunnel --a; rm x", "tunnel | tee", "tunnel $(id)", "tunnel `id`", "tunnel > out"]
)
def test_proxy_command_with_shell_syntax_is_left_unredirected(tmp_path, command):
    assert cloud._log_proxy_stderr(command, tmp_path / "run.log") == command


@_POSIX_ONLY
def test_run_logs_are_private_and_only_the_newest_twenty_are_kept(fake):
    cloud.CLOUD_LOG_DIR.mkdir(parents=True)
    for day in range(1, 26):
        (cloud.CLOUD_LOG_DIR / f"2020-01-{day:02d}.log").touch()
    created = cloud._new_run_log()
    kept = sorted(path.name for path in cloud.CLOUD_LOG_DIR.glob("*.log"))
    assert len(kept) == cloud.CLOUD_LOG_KEEP
    assert created is not None and created.name == kept[-1]
    assert "2020-01-06.log" not in kept and "2020-01-07.log" in kept
    assert stat.S_IMODE(cloud.CLOUD_LOG_DIR.stat().st_mode) == 0o700
    assert stat.S_IMODE(created.stat().st_mode) == 0o600


def test_failed_remote_command_shows_the_redacted_tunnel_log_tail(tmp_path):
    log = tmp_path / "run.log"
    log.write_text(
        "Waiting for sandboxes/x to be running...\n"
        "Error: tunnel closed; token=dapi0123456789abcdef0123\n"
    )
    endpoint = cloud.SSHEndpoint(
        ssh=SSH, user="u", hostname="h", port="22", identity="/k", options=(), log=log
    )
    with pytest.raises(RuntimeError) as error:
        cloud._remote_output(
            endpoint, _ok(returncode=255, stderr="Connection closed by UNKNOWN port 65535\n")
        )
    message = str(error.value)
    assert "Connection closed by UNKNOWN port 65535" in message
    assert "Waiting for sandboxes/x to be running..." in message
    assert "dapi0123456789abcdef0123" not in message
    assert f"Full log: {log}" in message


def test_headless_tunnel_failure_points_at_the_run_log(fake, monkeypatch):
    interactive(monkeypatch, False)
    logs = []

    def tunnel_failed():
        log = max(cloud.CLOUD_LOG_DIR.glob("*.log"))
        log.write_text("Preparing sandbox SSH server (checking or uploading the CLI executable)\n")
        logs.append(log)

    fake.on_child = tunnel_failed
    fake.child_returncode = 255
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 255
    assert "Preparing sandbox SSH server" in result.output
    assert f"Full log: {logs[0]}" in result.output


def test_interactive_tunnel_loss_points_at_the_run_log(fake, monkeypatch):
    interactive(monkeypatch)
    fake.session_returncode = 255
    result = invoke("--profile", "test", "claude")
    assert "The connection to the Sandbox was lost" in result.output
    assert "Full log: " in result.output


# Launch lifecycle: Sandboxes this run creates are removed unless the agent takes them.


def test_headless_new_sandbox_runs_remote_ug_then_is_deleted(fake, monkeypatch):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.created_persistence == [False]
    assert fake.child_commands and "claude" in fake.child_commands[0]
    assert "-tt" not in fake.child_commands[0]
    assert fake.deleted == ["test-sbx"]
    assert "Deleted Sandbox test-sbx" in result.output
    assert fake.session_argv is None and fake.exec_argv is None


def test_created_sandbox_names_are_unique_per_launch(fake, monkeypatch):
    interactive(monkeypatch, False)
    invoke("--profile", "test", "claude", "-p", "one")
    invoke("--profile", "test", "claude", "-p", "two")
    first, second = fake.created_names
    assert first != second
    for name in (first, second):
        assert name.startswith("ug-cloud-claude-")
        assert len(name) <= 256


@pytest.mark.parametrize(("terminal", "forwarded"), [(True, False), (False, True)])
def test_headless_run_forwards_stdin_only_when_it_is_piped(fake, monkeypatch, terminal, forwarded):
    """Claude waits for piped input; a terminal has none, so the remote command gets /dev/null."""
    interactive(monkeypatch, terminal)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert (fake.child_stdin is None) is forwarded
    assert (fake.child_stdin == subprocess.DEVNULL) is not forwarded


def test_headless_child_failure_keeps_status_and_deletes_created(fake, monkeypatch):
    interactive(monkeypatch, False)
    fake.child_returncode = 7
    result = invoke("--profile", "test", "codex", "--model", "m", "exec", "hi")
    assert result.exit_code == 7
    assert fake.created_persistence == [False]
    assert fake.deleted == ["test-sbx"]


def test_reused_headless_sandbox_is_never_deleted_and_is_named(fake, monkeypatch):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", "--id", "existing", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.deleted == []
    assert "Sandbox retained: existing" in result.output
    assert "--profile test delete existing" in result.output


def test_interactive_setup_failure_deletes_created_sandbox(fake, monkeypatch):
    """H2: a failed setup before handoff must not leave a new Sandbox behind."""
    interactive(monkeypatch)
    fake.credentials_missing = True
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 1
    assert "Sandbox-provided Databricks authentication is missing" in result.output
    assert fake.deleted == ["test-sbx"]
    assert fake.session_argv is None


def test_interactive_ctrl_c_before_handoff_deletes_created_sandbox(fake, monkeypatch):
    interactive(monkeypatch)

    def interrupt():
        raise KeyboardInterrupt

    fake.on_probe = interrupt
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 130
    assert fake.deleted == ["test-sbx"]
    assert fake.session_argv is None


def test_interactive_failure_on_reused_sandbox_retains_it_with_commands(fake, monkeypatch):
    interactive(monkeypatch)
    fake.credentials_missing = True
    result = invoke("--profile", "test", "--id", "existing", "claude")
    assert result.exit_code == 1
    assert fake.deleted == []
    assert "Sandbox retained: existing" in result.output
    assert "Delete: ug cloud --profile test delete existing" in result.output


@pytest.mark.parametrize(
    "signum",
    [s for s in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGHUP", None)) if s],
)
@_POSIX_ONLY
def test_termination_signal_during_headless_run_deletes_created_sandbox(fake, monkeypatch, signum):
    """H1: SIGTERM/SIGHUP take the same cleanup path as Ctrl-C and restore the old handlers."""
    interactive(monkeypatch, False)
    before = signal.getsignal(signum)
    fake.on_child = lambda: os.kill(os.getpid(), signum)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 128 + signum
    assert fake.deleted == ["test-sbx"]
    assert signal.getsignal(signum) is before


def test_create_timeout_reconciles_by_unique_name_and_deletes(fake, monkeypatch):
    """M5: a timed-out create may still have made a Sandbox; find it by its name and remove it."""
    interactive(monkeypatch, False)

    def timed_out(t, name, *, persistent):
        fake.created_names.append(name)
        fake.rows = (fake.rows or []) + [{"name": "sandboxes/late-one", "display_name": name}]
        raise cloud.CreateTimedOut("timed out")

    monkeypatch.setattr(cloud, "create_sandbox", timed_out)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1
    assert "timed out" in result.output
    assert fake.deleted == ["late-one"]


def test_create_timeout_without_a_found_sandbox_names_it_and_points_at_list(fake, monkeypatch):
    """N1: a create still finishing server-side is found later only through its unique name."""
    interactive(monkeypatch, False)

    def timed_out(t, name, *, persistent):
        fake.created_names.append(name)
        raise cloud.CreateTimedOut("timed out")

    monkeypatch.setattr(cloud, "create_sandbox", timed_out)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1
    assert fake.created_names[0] in result.output
    assert "ug cloud --profile test list" in result.output
    assert fake.deleted == []


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
@_POSIX_ONLY
def test_second_signal_during_delete_still_deletes(fake, monkeypatch, signum):
    """S1: the first signal's exit code stands; a second one during cleanup changes nothing."""
    interactive(monkeypatch, False)
    fake.on_child = lambda: os.kill(os.getpid(), signum)
    fake.on_delete = lambda: os.kill(os.getpid(), signum)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    expected = 130 if signum == signal.SIGINT else 128 + signum
    assert result.exit_code == expected
    assert fake.deleted == ["test-sbx"]


@pytest.mark.parametrize(
    "signum", [s for s in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGHUP", None)) if s]
)
@_POSIX_ONLY
def test_second_termination_signal_during_cleanup_still_deletes(fake, monkeypatch, signum):
    """L1: a second TERM fired inside the delete must not escape cleanup with a traceback."""
    interactive(monkeypatch)
    before = signal.getsignal(signum)
    fake.on_probe = lambda: os.kill(os.getpid(), signum)
    fake.on_delete = lambda: os.kill(os.getpid(), signum)
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 128 + signum
    assert fake.deleted == ["test-sbx"]
    assert signal.getsignal(signum) is before


@_POSIX_ONLY
def test_second_ctrl_c_during_reconciliation_keeps_ownership(fake, monkeypatch):
    """S1: dropping `owned` on a second signal would leak the Sandbox this run created."""
    interactive(monkeypatch, False)

    def interrupted_create(t, name, *, persistent):
        fake.created_names.append(name)
        fake.rows = (fake.rows or []) + [{"name": "sandboxes/late-one", "display_name": name}]
        raise KeyboardInterrupt

    monkeypatch.setattr(cloud, "create_sandbox", interrupted_create)
    fake.on_list = lambda: os.kill(os.getpid(), signal.SIGINT)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 130
    assert fake.deleted == ["late-one"]


def test_cleanup_deletes_even_when_stderr_writes_raise(fake, monkeypatch):
    """S1: after a terminal hangup every stderr write raises OSError(EIO); delete first anyway."""
    interactive(monkeypatch, False)
    real_echo = cloud.typer.echo

    def broken_echo(*echo_args, **kwargs):
        message = str(echo_args[0]) if echo_args else ""
        if any(
            marker in message
            for marker in (
                "Deleted Sandbox",
                "Cleanup failed",
                "Sandbox retained",
                "Could not reach",
            )
        ):
            raise OSError("hangup")
        real_echo(*echo_args, **kwargs)

    monkeypatch.setattr(cloud.typer, "echo", broken_echo)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.deleted == ["test-sbx"]
    assert "Deleted Sandbox test-sbx" not in result.output


def test_spawn_failure_at_handoff_deletes_created_sandbox(fake, monkeypatch):
    """N2/L4: when the session never starts, the terminal was never handed over and this run
    still owns the Sandbox it created."""
    interactive(monkeypatch)
    monkeypatch.setattr(cloud, "popen", Mock(side_effect=OSError("ssh: not executable")))
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 1
    assert "ssh: not executable" in result.output
    assert fake.session_argv is None
    assert fake.deleted == ["test-sbx"]


def test_unreached_sandbox_is_not_advertised_as_retained(fake, monkeypatch):
    """U2: shell/delete hints for a Sandbox this run never contacted would mislead."""
    interactive(monkeypatch, False)
    monkeypatch.setattr(
        cloud, "ssh_endpoint", Mock(side_effect=RuntimeError("SSH discovery failed"))
    )
    result = invoke("--profile", "test", "--id", "typo-sbx", "claude", "-p", "hi")
    assert result.exit_code == 1
    assert "Could not reach Sandbox typo-sbx; nothing was created or deleted." in result.output
    assert "Sandbox retained: typo-sbx" not in result.output
    assert fake.deleted == []


def test_sandbox_named_matches_only_the_unique_display_name(fake):
    fake.rows = [
        {"name": "sandboxes/a", "display_name": "ug-cloud-claude-deadbeef"},
        {"name": "sandboxes/b", "display_name": "other"},
    ]
    assert cloud.sandbox_named(fake.target(), "ug-cloud-claude-deadbeef") == "a"
    assert cloud.sandbox_named(fake.target(), "ug-cloud-claude-00000000") is None


# Interactive handoff and resume pointer.


def test_interactive_handoff_allocates_pty_and_records_pointer(fake, monkeypatch):
    interactive(monkeypatch)
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 0, result.output
    argv = fake.session_argv
    assert argv[0] == SSH and "-tt" in argv
    script = argv[-1]
    assert "script -q -e -c" in script
    assert "UCODE_QUIET_STARTUP=1" in script
    target = fake.target()
    saved = cloud.read_json_safe(cloud.session_path(target, "claude"))
    assert saved["sandbox"] == "test-sbx"
    assert saved["session"] in script
    assert fake.deleted == []


def test_reused_sandbox_handoff_is_retained(fake, monkeypatch):
    interactive(monkeypatch)
    invoke("--profile", "test", "--id", "existing", "codex")
    assert fake.session_argv is not None
    assert fake.deleted == []


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_resume_reattaches_without_starting_another_agent(fake, monkeypatch, agent):
    interactive(monkeypatch)
    assert invoke("--profile", "test", "--id", "existing", agent).exit_code == 0
    started = fake.session_argv[-1]
    terminal = cloud.read_json_safe(cloud.session_path(fake.target(), agent))["terminal"]
    fake.rows = [_running("existing")]
    fake.terminal_status = _ok("live\n")
    result = invoke("--profile", "test", "resume", agent)
    assert fake.probed_sandboxes == []
    assert result.exit_code == 0, result.output
    resumed = fake.session_argv[-1]
    assert "attach-session" in resumed
    assert "new-session" not in resumed
    assert "--resume" not in resumed and "resume --last" not in resumed
    assert fake.find_names == []  # Onboarding can still be waiting for input.
    assert fake.created_names == fake.deleted == []
    assert terminal in resumed and terminal in started


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_resume_after_normal_exit_uses_the_saved_conversation(fake, monkeypatch, agent):
    interactive(monkeypatch)
    assert invoke("--profile", "test", "--id", "existing", agent).exit_code == 0
    saved = cloud.read_json_safe(cloud.session_path(fake.target(), agent))
    session = saved["session"]
    if agent == "claude":
        fake.transcripts[f"{session}.jsonl"] = "/saved/conversation.jsonl"
    result = invoke("--profile", "test", "resume", agent)
    assert result.exit_code == 0, result.output
    expected = f"--resume {session}" if agent == "claude" else "resume --last"
    assert expected in fake.session_argv[-1]
    assert "attach-session" not in fake.session_argv[-1]


@pytest.mark.parametrize("reason", ["lost-ssh", "invalid-response", "extra-args"])
def test_resume_does_not_risk_a_duplicate_or_drop_arguments(fake, monkeypatch, reason):
    interactive(monkeypatch)
    assert invoke("--profile", "test", "--id", "existing", "codex").exit_code == 0
    fake.session_argv = None
    fake.terminal_status = {
        "lost-ssh": _ok(returncode=255),
        "invalid-response": _ok("unknown"),
        "extra-args": _ok("live"),
    }[reason]
    extra = ["--model", "other"] if reason == "extra-args" else []
    result = invoke("--profile", "test", "resume", "codex", *extra)
    assert result.exit_code != 0
    assert fake.session_argv is None
    assert fake.created_names == fake.deleted == []


@pytest.fixture
def short_home():
    """Makes short, throwaway home directories under /tmp and removes them afterwards.

    The live terminal needs a socket path that fits, which pytest's tmp_path can exceed.
    """
    made = []

    def make():
        made.append(Path(tempfile.mkdtemp(prefix="ug", dir="/tmp")))
        return made[-1]

    yield make
    for path in made:
        shutil.rmtree(path, ignore_errors=True)


def _sandbox_shell(
    tmp_path,
    *,
    home,
    terminal=None,
    require_live_terminal=False,
    hold_input_for_tmux=False,
    **tools,
):
    """Run a launch command in bash against a PATH holding only stub tools.

    ``tools`` maps a tool name to its stub body; ``None`` omits the tool. The stub ``script``
    prints the TERM it received and exits 17, which stands in for the original terminal.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("mkdir", "env", "chmod", "mv", "sh", "cat"):
        if tool not in tools:
            (bin_dir / tool).symlink_to(shutil.which(tool))
    stubs = {
        "tmux": 'echo ran > "$HOME/tmux-ran"; exit 0',
        "python3": f'exec {shlex.quote(sys.executable)} "$@"',
        "infocmp": "exit 0",
        "stty": "exit 0",
        "script": 'printf "%s|%s" "$TERM" "$4"; exit 17',
        **tools,
    }
    for name, body in stubs.items():
        if body is not None:
            stub = bin_dir / name
            stub.write_text(f"#!/bin/sh\n{body}\n")
            stub.chmod(0o755)
    target = cloud.Target(WORKSPACE, None, None, str(tmp_path / "project"))
    command = cloud.remote_command(
        target,
        ["ug", "codex"],
        tty=True,
        terminal=terminal or uuid.uuid4().hex,
        require_live_terminal=require_live_terminal,
    )
    argv = ["/bin/bash", "-c", shlex.split(command)[2]]
    with subprocess.Popen(
        argv,
        env={"PATH": str(bin_dir), "HOME": str(home)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE,
        text=True,
    ) as process:
        stop = threading.Event()
        closer = None
        if hold_input_for_tmux:
            duplicate = os.dup(process.stdin.fileno())

            def close_after_tmux_starts():
                try:
                    while not stop.wait(0.01):
                        if (home / "tmux-ran").exists() or process.poll() is not None:
                            break
                finally:
                    os.close(duplicate)

            closer = threading.Thread(target=close_after_tmux_starts)
            closer.start()
        try:
            stdout, stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            stop.set()
            if closer:
                closer.join()
            process.communicate()
            raise
        finally:
            stop.set()
            if closer:
                closer.join()
        code = process.returncode
    result = subprocess.CompletedProcess(argv, code, stdout, stderr)
    result.home = home
    return result


@_POSIX_ONLY
@_LINUX_ONLY
@pytest.mark.parametrize(
    "tools",
    [
        {"python3": None},
        {"__home": "unwritable"},
        {"__home": "long"},
        {"tmux": None},
        {"infocmp": 'test "$1" != screen-256color'},
        {"python3": "exit 1"},
    ],
    ids=["no-python", "unwritable-state", "long-home", "no-tmux", "no-terminfo", "python-too-old"],
)
def test_cloud_without_live_terminal_warns_and_runs_the_original_terminal(
    monkeypatch, tmp_path, short_home, tools
):
    monkeypatch.setenv("TERM", "xterm-256color")
    tools = dict(tools)
    home = short_home()
    if (kind := tools.pop("__home", None)) == "unwritable":
        if os.geteuid() == 0:
            pytest.skip("root can write to any directory")
        # The directory exists, so `mkdir -p` succeeds, but nothing can be created in it.
        (home / ".ug-cloud").mkdir(mode=0o500)
    elif kind == "long":
        home = home / ("h" * 40)
        home.mkdir()
    result = _sandbox_shell(tmp_path, home=home, **tools)
    if kind == "unwritable":
        assert result.returncode != 0
        assert "Could not update terminal records" in result.stderr
        assert "exec ug codex" not in result.stdout
        return
    assert result.returncode == 17, result.stderr
    assert "exec ug codex" in result.stdout
    assert cloud.LIVE_RESUME_UNAVAILABLE in result.stderr
    # The fallback leaves a start record when it can, so a failed run is not "never started".
    started = list((result.home / ".ug-cloud").glob("*.started"))
    exited = list((result.home / ".ug-cloud").glob("*.exit"))
    assert bool(started) is bool(exited) is (kind != "unwritable")
    # The fallback agent's own exit is recorded, so a later resume reopens the transcript.
    assert all(path.read_text().strip() == "17" for path in exited)


@_POSIX_ONLY
def test_fallback_does_not_start_the_agent_when_the_project_directory_cannot_be_made(
    monkeypatch, tmp_path, short_home
):
    """The best-effort record write must not swallow a failed mkdir or cd."""
    monkeypatch.setenv("TERM", "xterm-256color")
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, so nothing can be created beneath it")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("mkdir", "env", "chmod", "mv", "sh"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    (bin_dir / "script").write_text('#!/bin/sh\necho started > "$HOME/agent-ran"\n')
    (bin_dir / "script").chmod(0o755)  # tmux, python3 and infocmp are absent: the fallback.
    home = short_home()
    target = cloud.Target(WORKSPACE, None, None, str(blocker / "project"))
    command = cloud.remote_command(target, ["ug", "codex"], tty=True, terminal=uuid.uuid4().hex)
    result = subprocess.run(
        ["/bin/bash", "-c", shlex.split(command)[2]],
        env={"PATH": str(bin_dir), "HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert not (home / "agent-ran").exists()


@_POSIX_ONLY
@_LINUX_ONLY
def test_claimed_resume_refuses_fallback_when_terminal_support_disappears(tmp_path, short_home):
    result = _sandbox_shell(tmp_path, home=short_home(), tmux=None, require_live_terminal=True)
    assert result.returncode != 0
    assert "terminal support disappeared after the readiness check" in result.stderr
    assert "ug cloud shell" in result.stderr and "fresh launch" in result.stderr
    assert "exec ug codex" not in result.stdout


@_POSIX_ONLY
@_LINUX_ONLY
@pytest.mark.parametrize("with_tmux", [False, True])
def test_terminal_launch_refuses_when_attempt_activation_fails(tmp_path, short_home, with_tmux):
    home = short_home()
    terminal, old = uuid.uuid4().hex, uuid.uuid4().hex
    state = home / ".ug-cloud"
    state.mkdir()
    (state / f"{terminal}.attempt").write_text(old)
    (state / f"{terminal}.{old}.exit").write_text("0")
    if with_tmux:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        mv = bin_dir / "mv"
        mv.write_text("#!/bin/sh\nexit 1\n")
        mv.chmod(0o755)
        tmux = bin_dir / "tmux"
        tmux.write_text("#!/bin/sh\nexit 0\n")
        tmux.chmod(0o755)
        marker = tmp_path / "agent-started"
        launch = shlex.join([sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"])
        argv = cloud._terminal_client(terminal, launch, False, "", attempt=uuid.uuid4().hex)
        pane = argv[argv.index("new-session") + 3]
        result = subprocess.run(
            shlex.split(pane),
            env={**os.environ, "TMUX_TMPDIR": str(state), "PATH": f"{bin_dir}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert not marker.exists()
    else:
        result = _sandbox_shell(tmp_path, home=home, terminal=terminal, tmux=None, mv="exit 1")
        assert "exec ug codex" not in result.stdout
    assert (state / f"{terminal}.attempt").read_text() == old
    assert result.returncode != 0
    assert "Could not update terminal records" in result.stderr
    assert "disk space or permissions" in result.stderr
    assert "ug cloud shell" in result.stderr


@_POSIX_ONLY
@_LINUX_ONLY
def test_cloud_with_everything_it_needs_does_not_fall_back(monkeypatch, tmp_path, short_home):
    """The control for the fallback cases: with every tool present the terminal client runs."""
    monkeypatch.setenv("TERM", "xterm-256color")
    result = _sandbox_shell(tmp_path, home=short_home(), hold_input_for_tmux=True)
    assert result.returncode == 0, result.stderr
    assert "Live resume unavailable" not in result.stderr and result.stdout == ""
    assert (result.home / "tmux-ran").exists()  # The client reached tmux, not the fallback.


@_POSIX_ONLY
@_LINUX_ONLY
def test_sandbox_shell_gives_fallback_reader_eof(tmp_path, short_home):
    result = _sandbox_shell(
        tmp_path,
        home=short_home(),
        tmux=None,
        script="if read value; then exit 42; else printf eof; exit 17; fi",
    )
    assert result.returncode == 17
    assert result.stdout == "eof"


@_POSIX_ONLY
@_LINUX_ONLY
@pytest.mark.parametrize(
    ("term", "known", "expected"),
    [("xterm-ghostty", False, "xterm-256color"), ("xterm-kitty", True, "xterm-kitty")],
)
def test_cloud_client_terminal_the_image_lacks_falls_back_to_a_known_one(
    monkeypatch, tmp_path, short_home, term, known, expected
):
    """The local terminal can be one the image has no terminfo for, such as xterm-ghostty."""
    monkeypatch.setenv("TERM", term)
    # No tmux, so the original terminal runs and prints the TERM it was given.
    result = _sandbox_shell(
        tmp_path,
        home=short_home(),
        tmux=None,
        infocmp=f'test "$1" != {term}' if not known else "exit 0",
    )
    assert result.stdout.startswith(f"{expected}|"), result.stderr


@_POSIX_ONLY
@pytest.mark.parametrize("fail_cd", [False, True])
def test_terminal_launch_never_runs_when_project_setup_fails(tmp_path, fail_cd):
    project = tmp_path / "project"
    project.write_text("not a directory")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "started"
    script = bin_dir / "script"
    script.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n")
    script.chmod(0o755)
    if fail_cd:
        mkdir = bin_dir / "mkdir"
        mkdir.write_text("#!/bin/sh\nexit 0\n")
        mkdir.chmod(0o755)
    target = cloud.Target(WORKSPACE, None, None, str(project))
    command = cloud.remote_command(target, ["ug", "codex"], tty=True, terminal="a" * 32)
    result = subprocess.run(
        ["/bin/bash", "-c", shlex.split(command)[2]],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert not marker.exists()


@_POSIX_ONLY
@_LINUX_ONLY
@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("resumed", [False, True])
def test_bookmark_uploads_do_not_hold_terminal_exit(tmp_path, agent, resumed):
    state = tmp_path / "state"
    state.mkdir()
    calls, started = tmp_path / "calls", tmp_path / "started"
    release, finished = tmp_path / "release", tmp_path / "finished"
    helper = tmp_path / "helper"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "phase = sys.argv[-4]\n"
        "with open(os.environ['CALLS'], 'a') as out: out.write(phase + '\\n')\n"
        "if phase == 'start':\n"
        "    Path(os.environ['STARTED']).touch()\n"
        "    while not Path(os.environ['RELEASE']).exists(): time.sleep(.05)\n"
        "    Path(os.environ['FINISHED']).touch()\n"
        "raise SystemExit(1)\n"
    )
    helper.chmod(0o755)
    tmux = tmp_path / "tmux"
    tmux.write_text("#!/bin/sh\nexit 0\n")
    tmux.chmod(0o755)
    terminal = uuid.uuid4().hex
    session = str(uuid.uuid4()) if resumed or agent == "claude" else None
    attempt = uuid.uuid4().hex
    watcher = cloud._bookmark_watcher(
        sys.executable, str(helper), uuid.uuid4().hex, terminal, agent, "/src/app", session, attempt
    )
    if session:
        program = "import os,time; from pathlib import Path; p=Path(os.environ['STARTED']);\nwhile not p.exists(): time.sleep(.05)\nraise SystemExit(23)"
        launch = shlex.join([sys.executable, "-c", program])
    else:
        launch = "sh -c 'exit 23'"
    argv = cloud._terminal_client(terminal, launch, False, "", watcher, attempt)
    pane = argv[argv.index("new-session") + 3]
    env = {
        **os.environ,
        "TMUX_TMPDIR": str(state),
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "CALLS": str(calls),
        "STARTED": str(started),
        "RELEASE": str(release),
        "FINISHED": str(finished),
    }
    try:
        result = subprocess.run(shlex.split(pane), env=env, capture_output=True, timeout=10)
        assert result.returncode == 23
        assert (state / f"{terminal}.{attempt}.exit").read_text().strip() == "23"
        if session:
            assert started.exists() and not finished.exists()
            release.touch()
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline and (
                not calls.exists() or len(calls.read_text().splitlines()) < 2
            ):
                time.sleep(0.1)
            assert calls.read_text().splitlines() == ["start", "exit"]
        else:
            assert not calls.exists()
    finally:
        release.touch()


@_POSIX_ONLY
@_LINUX_ONLY
def test_bookmark_watcher_survives_hangup(tmp_path):
    calls = tmp_path / "calls"
    helper = tmp_path / "helper"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "with open(os.environ['CALLS'], 'a') as out: out.write(sys.argv[-4] + '\\n')\n"
        "print(sys.argv[-5])\n"
    )
    helper.chmod(0o755)
    exit_record = tmp_path / "exit"
    session = str(uuid.uuid4())
    watcher = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-c",
            cloud._BOOKMARK_WATCHER,
            str(helper),
            uuid.uuid4().hex,
            uuid.uuid4().hex,
            "claude",
            "/src/app",
            session,
            uuid.uuid4().hex,
            str(cloud._BOOKMARK_LIFETIME_SECONDS),
            str(exit_record),
            str(os.getpid()),
        ],
        env={**os.environ, "CALLS": str(calls)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and watcher.poll() is None:
            if calls.exists() and calls.read_text().splitlines() == ["start"]:
                break
            time.sleep(0.05)
        assert calls.exists() and calls.read_text().splitlines() == ["start"]
        watcher.send_signal(signal.SIGHUP)
        exit_record.touch()
        assert watcher.wait(timeout=5) == 0
        assert calls.read_text().splitlines() == ["start", "exit"]
    finally:
        if watcher.poll() is None:
            watcher.kill()
            watcher.wait()


@_POSIX_ONLY
@_LINUX_ONLY
def test_watcher_records_discovered_codex_id_before_exit(tmp_path):
    calls, exit_record = tmp_path / "calls", tmp_path / "exit"
    helper = tmp_path / "helper"
    session = str(uuid.uuid4())
    helper.write_text(
        f"#!{sys.executable}\n"
        "import os,sys\n"
        "with open(os.environ['CALLS'], 'a') as out: out.write(sys.argv[-4] + ':' + sys.argv[-5] + '\\n')\n"
        "print(sys.argv[-5])\n"
    )
    helper.chmod(0o755)
    codex_home = tmp_path / "codex-home"
    rollout = codex_home / "sessions" / "rollout-test.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": session, "cwd": str(tmp_path), "source": "cli"},
            }
        )
    )
    agent = subprocess.Popen(
        [
            "codex",
            "-c",
            "import sys,time; f=open(sys.argv[1]); print('ready',flush=True); time.sleep(15)",
            str(rollout),
        ],
        executable=sys.executable,
        stdout=subprocess.PIPE,
        text=True,
    )
    watcher = None
    try:
        assert agent.stdout.readline().strip() == "ready"
        watcher = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                cloud._BOOKMARK_WATCHER,
                str(helper),
                uuid.uuid4().hex,
                uuid.uuid4().hex,
                "codex",
                str(tmp_path),
                "",
                uuid.uuid4().hex,
                str(cloud._BOOKMARK_LIFETIME_SECONDS),
                str(exit_record),
                str(os.getpid()),
            ],
            env={**os.environ, "CALLS": str(calls), "CODEX_HOME": str(codex_home)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and (
            not calls.exists() or not calls.read_text().startswith("start:")
        ):
            time.sleep(0.05)
        assert calls.read_text().startswith("start:" + session) and watcher.poll() is None
        assert not exit_record.exists()
        exit_record.touch()
        assert watcher.wait(timeout=5) == 0
        assert calls.read_text().splitlines() == ["start:" + session, "exit:" + session]
    finally:
        if watcher is not None and watcher.poll() is None:
            watcher.kill()
            watcher.wait()
        agent.terminate()
        agent.wait(timeout=5)


@_POSIX_ONLY
@_LINUX_ONLY
def test_bookmark_watcher_has_a_bounded_lifetime(tmp_path):
    helper = tmp_path / "helper"
    session = str(uuid.uuid4())
    helper.write_text(f"#!{sys.executable}\nprint({session!r})\n")
    helper.chmod(0o755)
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            cloud._BOOKMARK_WATCHER,
            str(helper),
            uuid.uuid4().hex,
            uuid.uuid4().hex,
            "claude",
            "/src/app",
            session,
            uuid.uuid4().hex,
            "1",
            str(tmp_path / "no-exit"),
            str(os.getpid()),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
    )
    assert result.returncode == 0


@_POSIX_ONLY
@_LINUX_ONLY
def test_bookmark_watcher_still_attempts_exit_after_retry_budget(tmp_path):
    calls, exit_record = tmp_path / "calls", tmp_path / "exit"
    helper = tmp_path / "helper"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import os,sys\n"
        "with open(os.environ['CALLS'], 'a') as out: out.write(sys.argv[-4] + '\\n')\n"
        "raise SystemExit(1)\n"
    )
    helper.chmod(0o755)
    script = (
        "from ucode import cloud_saved; cloud_saved.BookmarkRetry.MAX_FAILURES = 1\n"
        + cloud._BOOKMARK_WATCHER
    )
    watcher = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-c",
            script,
            str(helper),
            uuid.uuid4().hex,
            uuid.uuid4().hex,
            "claude",
            "/src/app",
            str(uuid.uuid4()),
            uuid.uuid4().hex,
            str(cloud._BOOKMARK_LIFETIME_SECONDS),
            str(exit_record),
            str(os.getpid()),
        ],
        env={**os.environ, "CALLS": str(calls)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and (
            not calls.exists() or not calls.read_text().splitlines()
        ):
            time.sleep(0.05)
        assert calls.read_text().splitlines() == ["start"]
        exit_record.touch()
        assert watcher.wait(timeout=10) == 0
        assert calls.read_text().splitlines() == ["start", "exit"]
    finally:
        if watcher.poll() is None:
            watcher.kill()
            watcher.wait()


@_POSIX_ONLY
@_LINUX_ONLY
def test_bookmark_watcher_finishes_after_parent_exits(tmp_path):
    calls, exit_record = tmp_path / "calls", tmp_path / "exit"
    helper = tmp_path / "helper"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import os,sys,time\n"
        "with open(os.environ['CALLS'], 'a') as out: out.write(sys.argv[-4] + '\\n')\n"
        "if sys.argv[-4] == 'start': time.sleep(.5)\n"
        "print(sys.argv[-5])\n"
    )
    helper.chmod(0o755)
    args = [
        sys.executable,
        "-I",
        "-c",
        cloud._BOOKMARK_WATCHER,
        str(helper),
        uuid.uuid4().hex,
        uuid.uuid4().hex,
        "claude",
        "/src/app",
        str(uuid.uuid4()),
        uuid.uuid4().hex,
        str(cloud._BOOKMARK_LIFETIME_SECONDS),
        str(exit_record),
    ]
    script = f'{shlex.join(args)} "$$" </dev/null >/dev/null 2>&1 & while [ ! -s "$CALLS" ]; do /bin/sleep .02; done; : > {shlex.quote(str(exit_record))}'
    result = subprocess.run(
        ["/bin/sh", "-c", script], env={**os.environ, "CALLS": str(calls)}, timeout=5
    )
    assert result.returncode == 0
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and calls.read_text().splitlines() != ["start", "exit"]:
        time.sleep(0.05)
    assert calls.read_text().splitlines() == ["start", "exit"]


@_POSIX_ONLY
@_LINUX_ONLY
def test_terminal_state_distinguishes_reboot_from_unconfirmed(monkeypatch, tmp_path):
    terminal, attempt = uuid.uuid4().hex, uuid.uuid4().hex
    state = tmp_path / ".ug-cloud"
    state.mkdir()
    (state / f"{terminal}.attempt").write_text(attempt)
    started = state / f"{terminal}.{attempt}.started"
    started.write_text(Path("/proc/sys/kernel/random/boot_id").read_text())
    fake_tmux = tmp_path / "tmux"
    fake_tmux.write_text("#!/bin/sh\nexit 1\n")
    fake_tmux.chmod(0o755)

    def remote(_target, _endpoint, command):
        return subprocess.check_output(
            ["bash", "-c", shlex.split(command)[2]],
            text=True,
            timeout=5,
            env={**os.environ, "HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin"},
        )

    monkeypatch.setattr(cloud, "remote_checked", remote)
    target = cloud.Target(WORKSPACE, None, None, "/src/app")
    assert cloud._terminal_state(target, None, terminal, managed=False) == "unconfirmed"
    started.write_text(str(uuid.uuid4()))
    assert cloud._terminal_state(target, None, terminal, managed=False) == "ended"
    started.write_text("")
    assert cloud._terminal_state(target, None, terminal, managed=False) == "unconfirmed"
    fake_tmux.write_text("#!/bin/sh\nexit 0\n")
    assert cloud._terminal_state(target, None, terminal, managed=False) == "live"


@_POSIX_ONLY
@_LINUX_ONLY
def test_codex_discovery_reads_open_descendant_rollout(monkeypatch, tmp_path):
    root = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(root))
    rollout = root / "sessions" / "rollout-test.jsonl"
    rollout.parent.mkdir(parents=True)
    session = str(uuid.uuid4())
    rollout.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": session, "cwd": str(tmp_path), "source": "cli"},
            }
        )
    )
    child = subprocess.Popen(
        [
            "codex",
            "-c",
            "import sys,time; f=open(sys.argv[1]); print('ready',flush=True); time.sleep(15)",
            str(rollout),
        ],
        executable=sys.executable,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        started = cloud_saved._process_start(os.getpid())
        assert started
        assert cloud_saved.discover_codex_session(str(tmp_path), os.getpid(), started) == session
        assert cloud_saved.discover_codex_session(str(tmp_path), os.getpid(), "recycled") is None
    finally:
        child.terminate()
        child.wait(timeout=5)


@_POSIX_ONLY
def test_cloud_terminal_client_reports_the_status_without_waitstatus_to_exitcode(tmp_path):
    """Python before 3.9 has no os.waitstatus_to_exitcode, and Sandbox images still ship it."""
    script = tmp_path / "client.py"
    script.write_text("import os\ndel os.waitstatus_to_exitcode\n" + cloud._TERMINAL_CLIENT)
    # Keep stdin open: its EOF would end the client before it reads the child's status.
    with subprocess.Popen(
        [sys.executable, "-I", str(script), "sh", "-c", "exit 7"],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as client:
        code = client.wait(timeout=20)
        stderr = client.stderr.read()
    assert code == 7, stderr


@_POSIX_ONLY
@_LINUX_ONLY
@pytest.mark.skipif(shutil.which("tmux") is None, reason="Needs tmux on the test host")
def test_cloud_terminal_survives_pipe_eof_and_replays_the_running_screen(
    tmp_path, monkeypatch, request
):
    """Real pipes and a real tmux server. Sending Ctrl+D instead of detaching fails this test."""
    # Run the PTY client with the test interpreter. Apple's Python 3.9 waits on stdin
    # after a macOS PTY reports EOF, unlike the Python 3.12 Sandbox.
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.delenv("TMUX", raising=False)
    # Isolate socket discovery and stay below the macOS Unix socket path length limit.
    home = Path(tempfile.mkdtemp(prefix="ug", dir="/tmp"))
    request.addfinalizer(lambda: shutil.rmtree(home, ignore_errors=True))
    monkeypatch.setenv("HOME", str(home))
    tmux_env = {**os.environ, "TMUX_TMPDIR": str(home / ".ug-cloud")}
    monkeypatch.setattr(cloud, "SESSION_DIR", tmp_path / "empty-cache")
    terminal = uuid.uuid4().hex
    target = cloud.Target(WORKSPACE, None, None, str(tmp_path / "a project"))
    target.bookmark_key = uuid.uuid4().hex
    bookmark_session = str(uuid.uuid4())
    calls = tmp_path / "tmux-bookmark-calls"
    helper = tmp_path / "bookmark-helper"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import os,sys\n"
        "with open(os.environ['BOOKMARK_CALLS'], 'a') as out: out.write(sys.argv[-4] + '\\n')\n"
        "print(sys.argv[-5])\n"
    )
    helper.chmod(0o755)
    monkeypatch.setenv("BOOKMARK_CALLS", str(calls))
    program = """
import os, sys, tty
from pathlib import Path
tty.setraw(0)
Path('launch').open('x').write(sys.argv[1])
os.write(1, b'\\x1b]2;Review: date picker\\x07')
print('READY', os.getpid(), flush=True)
key = os.read(0, 1)
Path('received').write_bytes(key)
sys.exit(17)
"""
    prompt = "a 'quoted' prompt; $(false) $HOME\nsecond line"

    other = uuid.uuid4().hex

    @contextlib.contextmanager
    def connect(attach, key=terminal):
        args = [] if attach else [sys.executable, "-I", "-c", program, prompt]
        directory = (
            target
            if key == terminal
            else cloud.Target(WORKSPACE, None, None, str(tmp_path / "other"))
        )
        command = cloud.remote_command(
            directory,
            args,
            tty=True,
            terminal=key,
            attach=attach,
            agent="codex",
            session=bookmark_session if key == terminal else None,
            bookmark_executable=str(helper),
            bookmark_python=sys.executable,
        )
        # Run the actual Sandbox command without loading the developer's login scripts.
        with subprocess.Popen(
            ["bash", "-c", shlex.split(command)[2]],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as client:
            try:
                yield client
            finally:
                if client.poll() is None:
                    client.kill()

    def wait_for_screen(client):
        screen = b""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if select.select([client.stdout], [], [], 0.1)[0]:
                data = os.read(client.stdout.fileno(), 8192)
                if not data:
                    break
                screen += data
                if match := re.search(rb"READY (\d+)", screen):
                    return match[1]
        pytest.fail(f"No running screen: {screen[-300:]!r}")

    def local_probe(_target, _endpoint, command, *, timeout):
        return subprocess.check_output(
            ["bash", "-c", shlex.split(command)[2]], text=True, timeout=timeout
        )

    monkeypatch.setattr(cloud, "ssh_endpoint", lambda *args, **kwargs: None)
    monkeypatch.setattr(cloud, "remote_checked", local_probe)
    try:
        with connect(False) as first:
            pid = wait_for_screen(first)

            def option(name):
                return subprocess.check_output(
                    [*cloud.tmux_argv(terminal), "show-options", "-sv", name],
                    text=True,
                    timeout=5,
                    env=tmux_env,
                ).strip()

            assert option("escape-time") == "0"
            assert option("default-terminal") == "screen-256color"
            assert "*:Tc" in option("terminal-overrides")
            first.stdin.close()
            first.wait(timeout=10)
        # The agent's title survives disconnection, even without a transcript.
        [(saved, state)] = cloud._discover_sessions(target, "local")
        assert saved == {
            "sandbox": "local",
            "terminal": terminal,
            "directory": target.directory,
            "agent": "codex",
            "session": bookmark_session,
        }
        assert not state.attached and state.title == "Review: date picker"
        assert not cloud.SESSION_DIR.exists()
        with connect(True) as second, connect(False, other) as neighbor:
            assert wait_for_screen(second) == pid
            assert wait_for_screen(neighbor) != pid
            with connect(True) as third:
                assert wait_for_screen(third) == pid
                second.wait(timeout=10)
                assert neighbor.poll() is None
                for client, key in [(third, b"x"), (neighbor, b"y")]:
                    client.stdin.write(key)
                    client.stdin.flush()
                    assert client.wait(timeout=10) == 17
        assert (tmp_path / "other" / "received").read_bytes() == b"y"
        assert (Path(target.directory) / "launch").read_text() == prompt
        assert (Path(target.directory) / "received").read_bytes() == b"x"
        # The pane records its own exit; that, not a missing socket, is what lets resume
        # reopen the transcript.
        attempt = (home / ".ug-cloud" / f"{terminal}.attempt").read_text()
        assert (home / ".ug-cloud" / f"{terminal}.{attempt}.exit").read_text().strip() == "17"
        assert (home / ".ug-cloud" / f"{terminal}.{attempt}.started").exists()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and (
            not calls.exists() or calls.read_text().splitlines() != ["start", "exit"]
        ):
            time.sleep(0.05)
        assert calls.read_text().splitlines() == ["start", "exit"]
    finally:
        for key in (terminal, other):
            subprocess.run(
                [*cloud.tmux_argv(key), "kill-server"], capture_output=True, timeout=5, env=tmux_env
            )


@_POSIX_ONLY
@_LINUX_ONLY
@pytest.mark.skipif(shutil.which("tmux") is None, reason="Needs tmux on the test host")
def test_tmux_activation_failure_reports_error_status(monkeypatch, tmp_path, short_home):
    home = short_home()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    mv = bin_dir / "mv"
    mv.write_text("#!/bin/sh\nexit 1\n")
    mv.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("TMUX", raising=False)
    terminal = uuid.uuid4().hex
    target = cloud.Target(WORKSPACE, None, None, str(tmp_path / "project"))
    command = cloud.remote_command(
        target, ["/bin/sh", "-c", "exit 77"], tty=True, terminal=terminal, agent="claude"
    )
    log = tmp_path / "terminal.log"
    try:
        with log.open("wb") as output:
            process = subprocess.Popen(
                ["bash", "-c", shlex.split(command)[2]],
                stdin=subprocess.PIPE,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
            try:
                assert process.wait(timeout=10) == 1
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        assert "Could not update terminal records" in log.read_text(errors="replace")
    finally:
        subprocess.run(
            [*cloud.tmux_argv(terminal), "kill-server"],
            capture_output=True,
            timeout=5,
            env={**os.environ, "TMUX_TMPDIR": str(home / ".ug-cloud")},
        )


@_POSIX_ONLY
@_LINUX_ONLY
@pytest.mark.skipif(shutil.which("tmux") is None, reason="Needs tmux on the test host")
def test_concurrent_claim_loser_does_not_replace_the_running_attempt(
    monkeypatch, tmp_path, short_home
):
    home = short_home()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("TMUX", raising=False)
    state = home / ".ug-cloud"
    state.mkdir()
    terminal, old = uuid.uuid4().hex, uuid.uuid4().hex
    (state / f"{terminal}.attempt").write_text(old)
    (state / f"{terminal}.{old}.exit").write_text("0")
    release = tmp_path / "release"
    ready_a, ready_b = tmp_path / "ready-a", tmp_path / "ready-b"
    target = cloud.Target(WORKSPACE, None, None, str(tmp_path / "project"))
    program = (
        "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); "
        "p=pathlib.Path(sys.argv[2]);\nwhile not p.exists(): time.sleep(.05)\nraise SystemExit(17)"
    )

    def command(ready):
        return cloud.remote_command(
            target,
            [sys.executable, "-I", "-c", program, str(ready), str(release)],
            tty=True,
            terminal=terminal,
            agent="codex",
        )

    # Both clients have selected the ended claim before either starts a session.
    commands = [command(ready_a), command(ready_b)]
    processes = []
    try:
        first = subprocess.Popen(
            ["bash", "-c", shlex.split(commands[0])[2]],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        processes.append(first)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not ready_a.exists() and first.poll() is None:
            time.sleep(0.05)
        assert ready_a.exists() and first.poll() is None
        attempt = (state / f"{terminal}.attempt").read_text()
        assert attempt != old
        second = subprocess.Popen(
            ["bash", "-c", shlex.split(commands[1])[2]],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        processes.append(second)
        assert second.wait(timeout=10) != 0
        assert not ready_b.exists()
        assert (state / f"{terminal}.attempt").read_text() == attempt
        release.touch()
        assert first.wait(timeout=10) == 17
        assert (state / f"{terminal}.{attempt}.exit").read_text().strip() == "17"
    finally:
        release.touch()
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
        subprocess.run(
            [*cloud.tmux_argv(terminal), "kill-server"],
            capture_output=True,
            timeout=5,
            env={**os.environ, "TMUX_TMPDIR": str(state)},
        )


def test_bad_terminal_identifies_shortcut_without_starting_an_agent(fake, monkeypatch):
    interactive(monkeypatch)
    path = cloud.session_path(fake.target(), "codex")
    cloud.atomic_write_json(path, {"sandbox": "existing", "terminal": "bad"})
    result = invoke("--profile", "test", "resume", "codex")
    assert result.exit_code != 0
    assert str(path) in result.output
    assert fake.session_argv is None


def _run_terminal_probe(monkeypatch, tmp_path, *, tmux, records=(), banner="", writable_state=True):
    """Run the real probe script in bash with a stub tmux and the given on-disk records."""
    terminal = uuid.uuid4().hex
    home = tmp_path / "home"
    state = home / ".ug-cloud"
    state.mkdir(parents=True)
    for kind in records:
        (state / f"{terminal}.{kind}").write_text("0\n")
    if not writable_state:
        state.chmod(0o500)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if tmux is not None:
        stub = bin_dir / "tmux"
        stub.write_text(f"#!/bin/sh\n{tmux}\n")
        stub.chmod(0o755)

    def remote(_t, _endpoint, command):
        return (
            banner
            + subprocess.run(
                ["/bin/bash", "-c", shlex.split(command)[2]],
                env={"PATH": str(bin_dir), "HOME": str(home)},
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )

    monkeypatch.setattr(cloud, "remote_checked", remote)
    return cloud._terminal_state(None, None, terminal, managed=False)


@_POSIX_ONLY
def test_terminal_state_never_needs_a_state_directory_the_launch_could_have_written(
    monkeypatch, tmp_path
):
    """A missing start record proves nothing when the fallback could not have written one."""
    if os.geteuid() == 0:
        pytest.skip("root can write to any directory")
    state = _run_terminal_probe(
        monkeypatch, tmp_path, tmux="exit 1", records=(), writable_state=False
    )
    assert state == "unconfirmed"


@_POSIX_ONLY
@pytest.mark.parametrize(
    ("tmux", "records", "expected"),
    [
        ("exit 0", (), "live"),
        # A socket that is gone says nothing; only the pane's own exit record confirms an exit.
        ("echo 'no server running on /tmp/x' >&2; exit 1", ("started", "exit"), "ended"),
        ("echo 'no server running on /tmp/x' >&2; exit 1", ("started",), "unconfirmed"),
        ("echo 'permission denied' >&2; exit 1", ("started",), "unconfirmed"),
        (None, ("started",), "unconfirmed"),
        ("echo 'no server running on /tmp/x' >&2; exit 1", (), "never"),
    ],
    ids=["live", "exited", "socket-gone", "denied", "no-tmux", "never-started"],
)
def test_terminal_state_trusts_only_the_pane_exit_record(
    monkeypatch, tmp_path, tmux, records, expected
):
    assert _run_terminal_probe(monkeypatch, tmp_path, tmux=tmux, records=records) == expected


@_POSIX_ONLY
def test_terminal_state_reads_the_last_line_past_a_login_banner(monkeypatch, tmp_path):
    state = _run_terminal_probe(
        monkeypatch, tmp_path, tmux="exit 0", banner="Welcome back\nlive?\n"
    )
    assert state == "live"


@_POSIX_ONLY
def test_discovery_on_a_sandbox_without_tmux_is_an_empty_complete_listing(tmp_path):
    result = subprocess.run(
        ["/bin/bash", "-c", cloud._DISCOVER_TERMINALS],
        env={"PATH": str(tmp_path), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.stdout.splitlines() == ["UG-DISCOVERY-COMPLETE"]


def test_headless_probe_skips_the_terminal_check_that_launches_pay_for():
    assert "UG_TERMINAL" in cloud._probe_command("https://w.cloud.databricks.com")
    headless = cloud._probe_command("https://w.cloud.databricks.com", terminal=False)
    assert "UG_TERMINAL" not in headless and "infocmp" not in headless


@_POSIX_ONLY
def test_discovery_skips_a_terminal_whose_agent_already_exited(tmp_path):
    """The pane writes its exit record before it closes, so a closing session is not offered."""
    import socket

    home = Path(tempfile.mkdtemp(prefix="ug", dir="/tmp"))
    try:
        sockets = home / ".ug-cloud" / f"tmux-{os.getuid()}"
        sockets.mkdir(parents=True, mode=0o700)
        live, done = uuid.uuid4().hex, uuid.uuid4().hex
        bound = []
        for terminal in (live, done):
            server = socket.socket(socket.AF_UNIX)
            server.bind(str(sockets / f"ug-cloud-{terminal}"))
            bound.append(server)
        (home / ".ug-cloud" / f"{done}.exit").write_text("0\n")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "tmux"
        stub.write_text("#!/bin/sh\necho 'agent:0:1700000000::Title'\n")
        stub.chmod(0o755)
        result = subprocess.run(
            ["bash", "-c", cloud._DISCOVER_TERMINALS],
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        for server in bound:
            server.close()
        assert [line.split(":")[0] for line in result.stdout.splitlines()] == [
            live,
            "UG-DISCOVERY-COMPLETE",
        ]
    finally:
        shutil.rmtree(home, ignore_errors=True)


@pytest.mark.parametrize("state", ["unconfirmed", "never"])
def test_resume_fails_closed_when_the_terminal_vanished_without_an_exit(fake, monkeypatch, state):
    interactive(monkeypatch)
    assert invoke("--profile", "test", "--id", "existing", "claude").exit_code == 0
    saved = cloud.read_json_safe(cloud.session_path(fake.target(), "claude"))
    fake.session_argv = None
    fake.terminal_status = _ok(f"{state}\n")
    result = invoke("--profile", "test", "resume", "claude")
    assert result.exit_code != 0
    assert fake.session_argv is None  # No second writer, no transcript resume.
    assert "shell" in result.output and "existing" in result.output
    if state == "unconfirmed":
        assert f"--resume {saved['session']}" in result.output.replace("\n", " ")


@pytest.mark.parametrize(
    ("state", "kept"), [("never", False), ("ended", True), ("unconfirmed", True), ("lost", True)]
)
def test_new_sandbox_is_deleted_only_when_the_agent_provably_never_started(
    fake, monkeypatch, state, kept
):
    interactive(monkeypatch)
    fake.session_returncode = 1
    fake.terminal_status = _ok(f"{state}\n") if state != "lost" else _ok(returncode=255)
    result = invoke("--profile", "test", "codex")
    assert result.exit_code == 1
    assert (fake.deleted == []) is kept
    assert ("Sandbox retained: test-sbx" in result.output) is kept


@pytest.mark.parametrize("had_previous", [True, False])
def test_deleting_the_new_sandbox_restores_the_shortcut_it_replaced(
    fake, monkeypatch, had_previous
):
    interactive(monkeypatch)
    path = cloud.session_path(fake.target(), "codex")
    previous = {"sandbox": "older", "session": None, "terminal": "a" * 32}
    if had_previous:
        cloud.atomic_write_json(path, previous)
    fake.session_returncode = 1
    fake.terminal_status = _ok("never\n")
    assert invoke("--profile", "test", "codex").exit_code == 1
    assert fake.deleted == ["test-sbx"]
    assert (cloud.read_json_safe(path) == previous) if had_previous else not path.exists()


def test_replacing_a_shortcut_to_a_live_agent_says_how_to_reach_it(fake, monkeypatch):
    interactive(monkeypatch)
    old = uuid.uuid4().hex
    cloud.atomic_write_json(
        cloud.session_path(fake.target(), "codex"), {"sandbox": "existing", "terminal": old}
    )
    fake.terminal_status = _ok("live\n")
    result = invoke("--profile", "test", "--id", "existing", "codex")
    assert result.exit_code == 0, result.output
    output = result.output.replace("\n", " ")
    assert "still running in Sandbox existing" in output and f"ug-cloud-{old}" in output


def test_probe_reporting_no_live_terminal_warns_and_launches_without_tmux(fake, monkeypatch):
    interactive(monkeypatch)
    original = fake._probe

    def script_only(command):
        return _ok("UG_TERMINAL=script\n" + original(command).stdout)

    monkeypatch.setattr(fake, "_probe", script_only)
    result = invoke("--profile", "test", "--id", "existing", "codex")
    assert result.exit_code == 0, result.output
    assert cloud.LIVE_RESUME_UNAVAILABLE in " ".join(result.output.split())
    assert "new-session" not in fake.session_argv[-1]
    assert cloud.read_json_safe(cloud.session_path(fake.target(), "codex"))["terminal"] is None


def test_exact_claim_refuses_when_probe_reports_no_live_terminal(fake, monkeypatch):
    interactive(monkeypatch)
    fake.rows = [_persistent(stopped=False)]
    fake.terminal_status = _ok("ended\n")
    original = fake._probe

    def script_only(command):
        return _ok("UG_TERMINAL=script\n" + original(command).stdout)

    monkeypatch.setattr(fake, "_probe", script_only)
    result = invoke("--profile", "test", "--id", "existing", "codex", "resume", str(uuid.uuid4()))
    assert result.exit_code != 0 and fake.session_argv is None
    assert "terminal support" in plain(result.output)
    assert "ug cloud shell" in plain(result.output)


@pytest.mark.parametrize("explicit_resume", [False, True])
def test_claude_without_live_terminal_only_falls_back_for_a_fresh_conversation(
    fake, monkeypatch, explicit_resume
):
    interactive(monkeypatch)
    fake.rows = [_persistent(stopped=False)]
    fake.probe = dict(MODERN_PAYLOAD, protocol=2, saved_sessions=True, wrapper_saved_sessions=True)
    fake.terminal_status = _ok("unconfirmed\n")
    original = fake._probe

    def script_only(command):
        return _ok("UG_TERMINAL=script\n" + original(command).stdout)

    monkeypatch.setattr(fake, "_probe", script_only)
    args = ["--resume", str(uuid.uuid4())] if explicit_resume else []
    result = invoke("--profile", "test", "--id", "existing", "claude", *args)
    if explicit_resume:
        assert result.exit_code != 0 and fake.session_argv is None
        assert "may still be running" in plain(result.output)
    else:
        assert result.exit_code == 0, result.output
        assert cloud.LIVE_RESUME_UNAVAILABLE in plain(result.output)
        assert "new-session" not in fake.session_argv[-1]
        assert "script" in fake.session_argv[-1]


def test_a_reused_sandbox_that_never_started_the_agent_keeps_its_working_shortcut(
    fake, monkeypatch
):
    interactive(monkeypatch)
    path = cloud.session_path(fake.target(), "codex")
    previous = {"sandbox": "existing", "session": None, "terminal": "a" * 32}
    cloud.atomic_write_json(path, previous)
    fake.session_returncode = 1
    fake.terminal_status = _ok("never\n")
    result = invoke("--profile", "test", "--id", "existing", "codex")
    assert result.exit_code == 1 and fake.deleted == []
    assert "Sandbox retained: existing" in result.output
    assert cloud.read_json_safe(path) == previous


def test_restoring_never_overwrites_a_newer_launchs_shortcut(fake):
    path = cloud.session_path(fake.target(), "codex")
    newer = {"sandbox": "elsewhere", "terminal": "b" * 32}
    cloud.atomic_write_json(path, newer)
    cloud._restore_shortcut(fake.target(), "codex", "test-sbx", "a" * 32, {"sandbox": "older"})
    assert cloud.read_json_safe(path) == newer


def test_unsaved_shortcut_keeps_the_terminal_the_picker_can_find(fake, monkeypatch):
    interactive(monkeypatch)

    def unwritable(path, data):
        raise OSError("read-only file system")

    monkeypatch.setattr(cloud, "atomic_write_json", unwritable)
    result = invoke("--profile", "test", "--id", "existing", "claude")
    assert result.exit_code == 0, result.output
    launched = fake.session_argv[-1]
    # The picker finds the terminal from the Sandbox's own metadata, so live mode stays on.
    assert "new-session" in launched and "Live resume is off" not in result.output
    # An exited agent with no shortcut prints the explicit transcript resume.
    assert "Resume: ug cloud --profile test --id existing" in result.output.replace("\n", " ")


def test_terminal_probe_and_attach_resolve_tools_like_the_launch(monkeypatch):
    seen = []
    monkeypatch.setattr(
        cloud, "remote_checked", lambda _t, _e, command: seen.append(command) or "live"
    )
    assert cloud._terminal_state(None, None, uuid.uuid4().hex, managed=True) == "live"
    t = cloud.Target(WORKSPACE, None, None, "/tmp/project")
    attach = cloud.remote_command(t, [], tty=True, managed=True, terminal="a" * 32, attach=True)
    for command in (*seen, attach):
        assert cloud_version.MANAGED_BIN_DIR in shlex.split(command)[2]


def test_interactive_session_exit_code_is_kept_and_hints_print_once(fake, monkeypatch):
    """L4: the session's own exit code is the launch's exit code; no remote printf."""
    fake.session_returncode = 7
    interactive(monkeypatch)
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 7
    assert fake.deleted == []
    assert "To continue from this machine:" in result.output
    assert result.output.count("Sandbox retained: test-sbx") == 1


def test_lost_ssh_session_prints_hints_and_keeps_the_sandbox(fake, monkeypatch):
    """L4: killing the local ssh must still show how to get back; the Sandbox keeps running."""
    fake.session_returncode = 255
    interactive(monkeypatch)
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 255
    assert fake.deleted == []
    assert "The connection to the Sandbox was lost; the Sandbox keeps running." in result.output
    assert "To continue from this machine:" in result.output
    assert "Delete: ug cloud --profile test delete test-sbx" in result.output


def test_termination_signal_during_session_stops_it_and_keeps_hints(fake, monkeypatch):
    """L4: a TERM to the parent stops the session, keeps the signal's code, and still prints
    hints."""
    interactive(monkeypatch)
    fake.session_wait_raises = cloud._Terminated(signal.SIGTERM)
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 128 + signal.SIGTERM
    assert fake.session_terminated
    assert fake.deleted == []
    assert "To continue from this machine:" in result.output


@pytest.mark.parametrize("stderr_is_terminal", [True, False])
@_POSIX_ONLY
def test_hints_after_a_dropped_connection_start_on_a_clean_line(
    fake, monkeypatch, stderr_is_terminal
):
    """A remote TUI leaves the cursor mid-line; only a terminal gets the line break."""
    interactive(monkeypatch)
    monkeypatch.setattr(cloud, "_stderr_attached", lambda: stderr_is_terminal)
    fake.session_returncode = 255
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 255
    lost = "The connection to the Sandbox was lost"
    assert lost in result.output
    # The runner folds the carriage return, leaving an empty line before the first hint.
    assert (f"\n\n{lost}" in result.output) is stderr_is_terminal


def test_interactive_session_restores_terminal_state(fake, monkeypatch):
    """L5a: a session that dies in raw mode must not leave the local tty that way."""
    termios = pytest.importorskip("termios")
    interactive(monkeypatch)
    attrs = ["saved-tty-attrs"]
    calls = []
    monkeypatch.setattr(termios, "tcgetattr", lambda fd: attrs)
    monkeypatch.setattr(
        termios, "tcsetattr", lambda fd, when, value: calls.append((fd, when, value))
    )
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 0, result.output
    assert calls == [(0, termios.TCSADRAIN, attrs)]


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_ssh_discovery_failure_preserves_previous_shortcut(fake, monkeypatch, agent):
    """An SSH setup failure must not replace a working shortcut with an unstarted session."""
    interactive(monkeypatch)
    target = fake.target(directory="/tmp/project")
    saved = {"sandbox": "previous", "session": "12345678-1234-1234-1234-123456789abc"}
    cloud.atomic_write_json(cloud.session_path(target, agent), saved)
    monkeypatch.setattr(
        cloud, "ssh_endpoint", Mock(side_effect=RuntimeError("SSH discovery failed"))
    )
    with pytest.raises(cloud.typer.Exit):
        cloud.launch(SimpleNamespace(obj=(None, "test", None, "/tmp/project"), args=[]), agent)
    assert cloud.read_json_safe(cloud.session_path(target, agent)) == saved
    assert fake.session_argv is None


def test_default_interactive_launch_ignores_previous_session(fake, monkeypatch):
    interactive(monkeypatch)
    target = fake.target(directory="/tmp/project")
    previous = "12345678-1234-1234-1234-123456789abc"
    cloud.atomic_write_json(
        cloud.session_path(target, "claude"), {"sandbox": "existing", "session": previous}
    )
    read_saved = Mock(side_effect=AssertionError("Default launch must not read saved sessions"))
    monkeypatch.setattr(cloud, "read_json_safe", read_saved)
    cloud.launch(SimpleNamespace(obj=(None, "test", None, "/tmp/project"), args=[]), "claude")
    read_saved.assert_not_called()
    assert fake.created_names
    saved = json.loads(cloud.session_path(target, "claude").read_text())
    assert saved["sandbox"] == "test-sbx"
    assert saved["session"] != previous


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_explicit_cloud_resume_reuses_previous_session_without_creation(fake, monkeypatch, agent):
    interactive(monkeypatch)
    session = "12345678-1234-1234-1234-123456789abc"
    target = fake.target(directory="/tmp/project")
    target.resume = True
    cloud.atomic_write_json(
        cloud.session_path(target, agent), {"sandbox": "existing", "session": session}
    )
    fake.rows = [{"name": "sandboxes/existing"}]
    fake.transcripts[f"{session}.jsonl"] = "/home/sandbox-agent/.claude/projects/x/a.jsonl\n"
    cloud.launch(SimpleNamespace(obj=(None, "test", None, "/tmp/project", True), args=[]), agent)
    assert fake.created_names == []
    assert fake.session_argv is not None
    if agent == "claude":
        assert f"--resume {session}" in fake.session_argv[-1]
        assert "--session-id" not in fake.session_argv[-1]
    else:
        assert "resume --last" in fake.session_argv[-1]


def test_explicit_resume_of_deleted_sandbox_fails_without_creation(fake, monkeypatch):
    interactive(monkeypatch)
    target = fake.target()
    target.resume = True
    cloud.atomic_write_json(cloud.session_path(target, "claude"), {"sandbox": "deleted"})
    fake.rows = []
    with pytest.raises(RuntimeError, match="no longer exists"):
        cloud.choose_previous(target, "claude", [], [])
    assert not cloud.session_path(target, "claude").exists()
    assert fake.created_names == []


def test_resume_after_incomplete_onboarding_fails_without_creating(fake, monkeypatch):
    interactive(monkeypatch)
    fake.rows = [{"name": "sandboxes/existing"}]
    target = fake.target(directory="/tmp/project")
    target.resume = True
    cloud.atomic_write_json(
        cloud.session_path(target, "claude"),
        {"sandbox": "existing", "session": "12345678-1234-1234-1234-123456789abc"},
    )
    with pytest.raises(cloud.typer.Exit):
        cloud.launch(
            SimpleNamespace(obj=(None, "test", None, "/tmp/project", True), args=[]), "claude"
        )
    assert fake.created_names == []
    assert fake.session_argv is None


def _save_claude_pointer(fake, *, sandbox="existing", directory="/tmp/project"):
    session = "12345678-1234-1234-1234-123456789abc"
    target = fake.target(directory=directory)
    cloud.atomic_write_json(
        cloud.session_path(target, "claude"), {"sandbox": sandbox, "session": session}
    )
    fake.rows = [{"name": f"sandboxes/{sandbox}"}]
    fake.transcripts[f"{session}.jsonl"] = "/home/sandbox-agent/.claude/projects/x/a.jsonl\n"
    return target, session


def test_claude_resume_sends_only_the_saved_session_id(fake, monkeypatch):
    """B1: a fresh --session-id alongside --resume is rejected by claude, so never add one."""
    interactive(monkeypatch)
    target, session = _save_claude_pointer(fake)
    result = invoke("--profile", "test", "--directory", "/tmp/project", "resume", "claude")
    assert result.exit_code == 0, result.output
    assert fake.created_names == []
    script = fake.session_argv[-1]
    assert f"--resume {session}" in script
    assert "--session-id" not in script
    # The transcript check searched the saved session's file, not a fresh ID's.
    assert fake.find_names == [f"{session}.jsonl"]
    saved = cloud.read_json_safe(cloud.session_path(target, "claude"))
    assert saved["sandbox"] == "existing" and saved["session"] == session


# Workspace selection and hints.


def test_saved_workspace_with_trailing_slash_selects_saved_profile(fake):
    fake.state = {"workspace": "https://test.cloud.databricks.com/", "profile": "test"}
    t = cloud.target("https://test.cloud.databricks.com", None, None, "/tmp/project")
    assert t.profile == "test"
    assert t.key == "https://test.cloud.databricks.com"


def test_saved_custom_oauth_profile_selects_and_hints_with_it(fake):
    fake.state = {
        "workspace": "https://test.cloud.databricks.com",
        "profile": "test",
        "custom_oauth": {"profile": "test-custom-oauth"},
    }
    t = cloud.target("https://test.cloud.databricks.com", None, None, "/tmp/project")
    assert t.profile == "test-custom-oauth"
    assert cloud.ug_cloud_command(t, "delete", "x") == "ug cloud delete x"
    generic = cloud.Target("https://test.cloud.databricks.com", "test", None, "/tmp/project")
    assert cloud.ug_cloud_command(generic, "delete", "x") == "ug cloud --profile test delete x"


def test_session_key_is_normalized_across_equivalent_workspace_strings(fake):
    a = cloud.Target("https://test.cloud.databricks.com", "test", None, "/tmp/p")
    b = cloud.Target("https://test.cloud.databricks.com/", "test", None, "/tmp/p")
    assert cloud.session_path(a, "claude") == cloud.session_path(b, "claude")


def test_hints_include_profile_when_saved_state_differs(fake):
    fake.state = {"workspace": "https://other.cloud.databricks.com", "profile": "other"}
    t = fake.target()
    hint = cloud.sandbox_retained_hint(t, "test-sbx")
    assert "--profile test shell test-sbx" in hint
    assert "--profile test delete test-sbx" in hint


def test_hints_omit_selection_only_when_saved_state_matches(fake):
    fake.state = {"workspace": "https://test.cloud.databricks.com/", "profile": "test"}
    assert cloud.ug_cloud_command(fake.target(), "delete", "x") == "ug cloud delete x"


def test_resume_hint_keeps_nondefault_scope_and_save_failure_fallback(fake):
    target = cloud.Target(
        "https://other.cloud.databricks.com", "other-profile", "existing", "/custom project"
    )
    hint = cloud.resume_instructions(target, "existing", "claude", "session")
    assert "--profile other-profile --directory '/custom project' resume claude" in hint
    assert "Shell: ug cloud --profile other-profile shell existing" in hint
    fallback = cloud.resume_instructions(target, "existing", "claude", "session", shortcut=False)
    assert "--id existing --directory '/custom project' claude --resume session" in fallback


def test_resume_errors_hint_the_exact_scope(fake, monkeypatch):
    """N3: a hint without --profile/--directory would start a conversation somewhere else."""
    target = fake.target(directory="/custom project")
    target.resume = True
    with pytest.raises(RuntimeError) as missing:
        cloud.choose_previous(target, "claude", [], [])
    assert "ug cloud --profile test --directory '/custom project' claude" in str(missing.value)

    endpoint = cloud.ssh_endpoint(fake.target(), "test-sbx")
    monkeypatch.setattr(cloud, "remote_checked", lambda *args, **kwargs: "")
    with pytest.raises(RuntimeError) as no_transcript:
        cloud._require_saved_transcript(
            target, endpoint, "sbx-1", "12345678-1234-1234-1234-123456789abc"
        )
    assert "ug cloud --profile test --id sbx-1 --directory '/custom project' claude" in str(
        no_transcript.value
    )


@_POSIX_ONLY
@pytest.mark.parametrize("custom", [False, True])
def test_saved_transcript_found_under_default_or_custom_config_root(
    fake, monkeypatch, tmp_path, custom
):
    session = "12345678-1234-1234-1234-123456789abc"
    home = tmp_path / "home"
    root = tmp_path / "claude-config" if custom else home / ".claude"
    (root / "projects" / "p").mkdir(parents=True)
    (root / "projects" / "p" / f"{session}.jsonl").write_text("{}")
    env = {**os.environ, "HOME": str(home)}
    env.pop("CLAUDE_CONFIG_DIR", None)
    if custom:
        env["CLAUDE_CONFIG_DIR"] = str(root)

    def run_locally(t, endpoint, command, **kwargs):
        # Stands in for ssh: the same `bash -lc` command string, in an environment we control.
        return subprocess.run(
            shlex.split(command), env=env, capture_output=True, text=True, check=True
        ).stdout

    monkeypatch.setattr(cloud, "remote_checked", run_locally)
    endpoint = cloud.ssh_endpoint(fake.target(), "test-sbx")
    cloud._require_saved_transcript(fake.target(), endpoint, "sbx-1", session)  # Does not raise.
    (root / "projects" / "p" / f"{session}.jsonl").unlink()
    with pytest.raises(RuntimeError, match="No saved Claude conversation"):
        cloud._require_saved_transcript(fake.target(), endpoint, "sbx-1", session)


def test_resume_hint_prints_once_locally_after_the_session(fake, monkeypatch):
    """L4/L6: hints print once from the local launcher, each on its own plain line, after the
    session ends — including when the connection is lost."""
    interactive(monkeypatch)
    fake.state = {"workspace": "https://test.cloud.databricks.com", "profile": "test"}
    result = invoke("--profile", "test", "claude")
    output = result.output
    assert "To continue from this machine:" in output
    assert "Resume: ug cloud resume claude" in output
    assert "Shell: ug cloud shell test-sbx" in output
    assert "Delete: ug cloud delete test-sbx" in output
    assert output.count("Sandbox retained: test-sbx") == 1
    # Locally printed, never through the remote session's command line.
    assert "Resume:" not in fake.session_argv[-1]
    assert "ug_status" not in fake.session_argv[-1]


# Forwarded arguments and option boundaries.


def test_profile_workspace_mismatch_rejected(fake):
    result = invoke(
        "--workspace",
        "https://wrong.cloud.databricks.com",
        "--profile",
        "test",
        "claude",
        "-p",
        "hi",
    )
    assert result.exit_code == 1
    assert "does not match" in result.output
    assert fake.child_commands == []


def test_forwarded_workspace_cannot_select_another_gateway(fake):
    result = invoke("--profile", "test", "claude", "--workspace", "https://other", "-p", "hi")
    assert result.exit_code != 0
    assert "before the agent" in result.output
    assert fake.child_commands == []


def test_profile_does_not_inherit_unrelated_token(monkeypatch):
    monkeypatch.setenv("DATABRICKS_TOKEN", "not-used")
    t = cloud.Target("https://test.cloud.databricks.com", "test", None, "/tmp/project")
    assert "DATABRICKS_TOKEN" not in t.env()
    assert t.env()["DATABRICKS_CONFIG_PROFILE"] == "test"


def test_help_has_no_remote_side_effects(fake):
    assert CliRunner().invoke(cloud.app, ["--help"]).exit_code == 0
    assert fake.child_commands == [] and fake.deleted == []


@pytest.mark.parametrize("agent", ["claude", "codex", "resume"])
def test_agent_help_explains_the_option_boundary(fake, agent):
    """U3: agent subcommands show no shared options, so their help must point at them."""
    result = invoke(agent, "--help")
    assert result.exit_code == 0
    # Rich may colour and wrap help inside a box depending on the runner's terminal.
    text = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    text = " ".join(re.sub(r"[│╭╮╰╯─]", " ", text).split())
    assert "ug cloud --help" in text
    if agent != "resume":
        assert f"ug cloud {agent} -- --help" in text
    assert fake.child_commands == []


def _remote_agent(fake):
    """The agent the remote `ug` was asked to run in the interactive session."""
    return re.search(r"/ug (claude|codex) --workspace", fake.session_argv[-1])[1]


def _managed_default(monkeypatch, agent):
    """The workspace's saved managed config, read from the same place plain `ug` reads it."""
    config = {"default_agent": agent, "enabled_agents": {agent: {}}} if agent else None
    monkeypatch.setattr(cloud, "load_managed_state", lambda _workspace: config)


@pytest.mark.parametrize("args", [(), ("--profile", "test")])
def test_bare_cloud_launches_claude_like_the_claude_command(fake, monkeypatch, args):
    """Scenario: `ug cloud` alone starts Claude, as `ug cloud claude` does."""
    interactive(monkeypatch)
    _managed_default(monkeypatch, None)
    fake.state = {"workspace": "https://test.cloud.databricks.com", "profile": "test"}
    result = invoke(*args)
    assert result.exit_code == 0, result.output
    assert len(fake.created_names) == 1
    assert fake.created_names[0].startswith("ug-cloud-claude")
    assert fake.created_persistence == [True]
    assert fake.session_argv is not None and "-tt" in fake.session_argv
    assert _remote_agent(fake) == "claude"


def test_bare_cloud_without_a_terminal_prints_help_and_creates_nothing(fake, monkeypatch):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test")
    assert result.exit_code == 0, result.output
    assert "Usage" in result.output and "claude" in result.output
    assert fake.created_names == [] and fake.child_commands == []
    assert fake.session_argv is None and fake.exec_argv is None


@pytest.mark.parametrize(
    "args", [("-p", "hi"), ("--model", "x"), ("--profile", "test", "-p", "hi")]
)
def test_agent_arguments_without_an_agent_name_get_a_clear_error(fake, monkeypatch, args):
    interactive(monkeypatch)
    result = invoke(*args)
    assert result.exit_code == 2
    text = " ".join(re.sub(r"[│╭╮╰╯─]", " ", result.output).split())
    assert 'Put agent arguments after the agent name: ug cloud claude -p "task"' in text
    assert fake.created_names == [] and fake.session_argv is None


@pytest.mark.parametrize("environment", [True, False])
@pytest.mark.parametrize("args", [(), ("--image-uri", "main.eng.events:v1", "codex")])
def test_temporary_home_for_interactive_launch(fake, monkeypatch, environment, args):
    interactive(monkeypatch)
    if environment:
        monkeypatch.setenv("UG_CLOUD_EPHEMERAL", "1")
    else:
        args = ("--ephemeral", *args)
    result = invoke("--profile", "test", *args)
    assert result.exit_code == 0, result.output
    assert fake.created_persistence == [False] and not fake.deleted
    assert "billed until you delete" not in plain(result.stderr)


@pytest.mark.parametrize("args", [("--id", "existing", "codex"), ("resume", "codex")])
def test_ephemeral_cannot_change_existing_storage(fake, monkeypatch, args):
    interactive(monkeypatch)
    monkeypatch.setenv("COLUMNS", "120")
    result = invoke("--profile", "test", "--ephemeral", *args)
    assert result.exit_code == 2
    message = plain(result.output.replace("│", " "))
    assert "--ephemeral" in message and "original storage settings" in message
    assert not fake.created_names and not fake.deleted and fake.session_argv is None


def test_ephemeral_default_does_not_block_reuse(fake, monkeypatch):
    interactive(monkeypatch)
    monkeypatch.setenv("UG_CLOUD_EPHEMERAL", "1")
    result = invoke("--profile", "test", "--id", "existing", "codex")
    assert result.exit_code == 0, result.output
    assert not fake.created_names and not fake.deleted


def test_bare_cloud_honours_the_managed_default_agent(fake, monkeypatch):
    interactive(monkeypatch)
    _managed_default(monkeypatch, "codex")
    result = invoke("--profile", "test")
    assert result.exit_code == 0, result.output
    assert fake.created_names[0].startswith("ug-cloud-codex")
    assert fake.created_persistence == [True]
    assert _remote_agent(fake) == "codex"


def test_bare_cloud_without_a_default_agent_uses_the_first_enabled_one(fake, monkeypatch):
    """Plain `ug` does the same when the managed config names no default agent."""
    interactive(monkeypatch)
    config = {"enabled_agents": {"codex": {}, "claude": {}}}
    monkeypatch.setattr(cloud, "load_managed_state", lambda _workspace: config)
    assert invoke("--profile", "test").exit_code == 0
    assert _remote_agent(fake) == "codex"


@pytest.mark.parametrize("agent", ["gemini", "cursor", ""])
def test_bare_cloud_falls_back_to_claude_for_an_agent_cloud_cannot_run(fake, monkeypatch, agent):
    interactive(monkeypatch)
    _managed_default(monkeypatch, agent)
    result = invoke("--profile", "test")
    assert result.exit_code == 0, result.output
    assert _remote_agent(fake) == "claude"


def test_group_help_says_bare_cloud_starts_an_agent(fake):
    text = " ".join(re.sub(r"[│╭╮╰╯─]", " ", invoke("--help").output).split())
    assert "ug cloud alone starts the default agent" in text


def test_help_after_the_separator_reaches_the_agent(fake, monkeypatch):
    """U3: `--help` after `--` goes to the Sandbox's ug command, not to ug cloud."""
    interactive(monkeypatch)
    result = invoke("--profile", "test", "claude", "--", "--help")
    assert result.exit_code == 0, result.output
    assert fake.session_argv is not None
    assert "--help" in fake.session_argv[-1]
    assert "Usage" not in result.output


def test_delete_asks_ug_and_only_yes_skips_the_prompt(monkeypatch, fake):
    """L5b: ug asks for confirmation itself, so a Databricks prompt never sits on a tty the
    remote TUI may have left in raw mode."""
    handoff = Mock()
    monkeypatch.setattr(cloud, "exec_or_spawn", handoff)
    declined = invoke("--profile", "test", "delete", "test-sbx", input="n\n")
    assert declined.exit_code == 0
    assert "Not deleted." in declined.output
    assert handoff.call_args is None
    accepted = invoke("--profile", "test", "delete", "test-sbx", input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert "Delete Sandbox test-sbx and its files?" in accepted.output
    assert "--auto-approve" in handoff.call_args.args[0]
    skipped = invoke("--profile", "test", "delete", "test-sbx", "--yes")
    assert skipped.exit_code == 0, skipped.output
    assert "Delete Sandbox test-sbx and its files?" not in skipped.output
    assert "--auto-approve" in handoff.call_args.args[0]


@pytest.mark.parametrize("args", [["claude", "-p", "hi"], ["codex", "exec", "hi"]])
def test_cloud_resume_rejects_headless_jobs(fake, args):
    result = invoke("--profile", "test", "resume", *args)
    assert result.exit_code != 0
    assert "interactive conversations" in result.output
    assert fake.child_commands == []


def test_cloud_resume_rejects_conflicting_sandbox_selection(fake):
    result = invoke("--profile", "test", "--id", "existing", "resume", "claude")
    assert result.exit_code != 0
    assert "not both" in result.output


def _running(sid):
    return {"name": f"sandboxes/{sid}", "status": {"state": "SANDBOX_STATE_RUNNING"}}


def _persistent(*, stopped=True):
    row = _running("existing")
    row["create_time"] = "2026-12-17T01:00:00Z"
    row["spec"] = {"storage": {"persistence_enabled": True}}
    if stopped:
        row["status"]["state"] = "SANDBOX_STATE_STOPPED"
    return row


@pytest.mark.parametrize("brief_create", [True, False])
def test_fresh_interactive_session_uses_created_sandbox_identity(fake, monkeypatch, brief_create):
    interactive(monkeypatch)
    row = _persistent(stopped=False) | {"name": "sandboxes/test-sbx"}
    fake.probe = dict(MODERN_PAYLOAD, protocol=2, saved_sessions=True, wrapper_saved_sessions=True)

    def create(t, name, *, persistent):
        assert persistent
        fake.rows = [row]
        return json.dumps({"name": row["name"]} if brief_create else row)

    monkeypatch.setattr(cloud, "create_sandbox", create)
    # A brief create reply carries no state, so the launch polls until the Sandbox is running.
    fake.sandbox_states = ["SANDBOX_STATE_RUNNING"]
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 0, result.output
    saved = cloud.read_json_safe(cloud.session_path(fake.target(), "claude"))
    key = cloud_saved.namespace(row)
    assert key in fake.session_argv[-1] and saved["terminal"] in fake.session_argv[-1]
    assert "cloud-bookmark" in fake.session_argv[-1]


@pytest.mark.parametrize("supported", [True, False])
def test_auto_matches_remote_ug_only_when_saved_session_support_is_missing(
    fake, local_ug, monkeypatch, supported
):
    interactive(monkeypatch)
    fake.probe = dict(
        MODERN_PAYLOAD, protocol=2, saved_sessions=True, wrapper_saved_sessions=supported
    )
    local_ug.direct_url = {
        "url": OFFICIAL,
        "vcs_info": {"vcs": "git", "commit_id": HEAD, "requested_revision": "main"},
    }
    fake.rows = [_persistent(stopped=False)]
    result = invoke("--profile", "test", "--id", "existing", "codex")
    assert result.exit_code == 0, result.output
    assert bool(fake.install_commands) is not supported
    assert "cloud-bookmark" in fake.session_argv[-1]
    assert ("cannot save cloud sessions" in result.output) is not supported


def test_hook_only_capability_does_not_enable_the_wrapper():
    old = cloud._status(dict(MODERN_PAYLOAD, saved_sessions=True))
    current = cloud._status(dict(MODERN_PAYLOAD, wrapper_saved_sessions=True))
    assert not old.wrapper_saved_sessions
    assert current.wrapper_saved_sessions


@pytest.mark.parametrize(
    ("field", "value"),
    [("executable", r"C:\Sandbox\ug.exe"), ("python_executable", r"C:\Sandbox\python.exe")],
)
def test_wrapper_capability_requires_sandbox_absolute_paths(field, value):
    payload = dict(MODERN_PAYLOAD, wrapper_saved_sessions=True)
    payload[field] = value
    assert not cloud._status(payload).wrapper_saved_sessions


def _bookmark(fake, row, agent, title, *, terminal=None, directory=cloud.DEFAULT_DIRECTORY):
    terminal = terminal or uuid.uuid4().hex
    session = str(uuid.uuid4())
    root = cloud_saved.folder("test@example.org", cloud_saved.namespace(row))
    fake.bookmarks[f"{root}/{terminal}.json"] = {
        "agent": agent,
        "directory": directory,
        "title": title,
        "session": session,
    }
    return terminal, session


def _picker(monkeypatch, answer):
    displayed = {}

    def pick(prompt, options, *, searchable):
        assert searchable
        displayed.update((key.split(":")[1], label) for key, label in options)
        return next((key for key, _ in options if key.split(":")[1] == answer), None)

    monkeypatch.setattr(cloud.ui, "prompt_for_selection", pick)
    return displayed


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_saved_picker_restarts_only_the_selected_conversation(fake, monkeypatch, agent):
    interactive(monkeypatch)
    row = _persistent()
    fake.rows = [row]
    first, session = _bookmark(fake, row, agent, "Retry policy", directory="/src/retry")
    second, other = _bookmark(fake, row, agent, "Time zones", directory="/src/timezones")
    third, _ = _bookmark(fake, row, "claude" if agent == "codex" else "codex", "Migration")
    pattern = ("*-" if agent == "codex" else "") + session + ".jsonl"
    fake.transcripts[pattern] = "/saved/conversation.jsonl"
    displayed = _picker(monkeypatch, first)
    assert not cloud.session_path(fake.target(), agent).exists()
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert set(displayed) == {first, second, third}
    assert "Retry policy" in displayed[first] and "saved · stopped" in displayed[first]
    assert "Restarting Sandbox existing" in result.output
    assert "Interrupted work won't run automatically" in result.output
    assert fake.started == ["existing"] and fake.probed_sandboxes == []
    assert fake.created_names == fake.deleted == []
    assert fake.find_names == [pattern]
    command = fake.session_argv[-1]
    expected = f"--resume {session}" if agent == "claude" else f"resume {session}"
    claim = cloud_saved.claim_terminal(cloud_saved.namespace(row), agent, session)
    assert expected in command and claim in command and other not in command
    assert "cd -- /src/retry" in command and "/src/timezones" not in command
    assert "--last" not in command and "--continue" not in command


def test_failed_sandbox_start_never_launches_saved_agent(fake, monkeypatch):
    interactive(monkeypatch)
    row = _persistent()
    fake.rows = [row]
    terminal, _ = _bookmark(fake, row, "codex", "Migration")
    _picker(monkeypatch, terminal)
    cli = fake._cli

    def fail_start(args):
        if args[1:3] == ["sandbox", "start"]:
            return _ok(returncode=1, stderr="cannot restart")
        return cli(args)

    monkeypatch.setattr(fake, "_cli", fail_start)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 1 and "cannot restart" in result.output
    assert fake.session_argv is None and not fake.remote_commands and not fake.deleted


def test_bookmark_exports_overlap_and_isolate_failures(fake, monkeypatch):
    import threading

    row = _persistent()
    for i in range(3):
        _bookmark(fake, row, "codex", str(i))
    cli = fake._cli
    barrier = threading.Barrier(3, timeout=5)

    def overlap(args):
        if args[1:3] == ["workspace", "export"]:
            barrier.wait()
            if fake.bookmarks[args[3]]["title"] == "1":
                return _ok(returncode=1, stderr="unavailable")
        return cli(args)

    monkeypatch.setattr(fake, "_cli", overlap)
    records, failed = cloud._saved_sessions(fake.target(), [row])
    assert failed and {state.title for _, state in records} == {"0", "2"}


@pytest.mark.parametrize("mode", ["delete", "owned", "refused", "workspace-error"])
def test_delete_cleans_only_the_deleted_sandbox_generation(fake, monkeypatch, mode):
    row = _persistent()
    fake.rows = [row]
    key = cloud_saved.namespace(row)
    root = cloud_saved.folder("test@example.org", key)
    terminal, _ = _bookmark(fake, row, "codex", "Migration")
    _bookmark(fake, row | {"create_time": "earlier"}, "claude", "Older sandbox")
    fake.bookmarks[f"{root}/personal.json"] = {}
    cli = fake._cli
    removed = []

    def delete(args):
        if args[1:3] == ["sandbox", "delete"] and mode == "refused":
            return _ok(returncode=7)
        if args[1:3] == ["workspace", "delete"]:
            assert fake.deleted == ["existing"]
            assert "--recursive" not in args
            removed.append(args[3])
            if mode == "workspace-error":
                return _ok(returncode=1, stderr="token=private")
            return _ok()
        return cli(args)

    monkeypatch.setattr(fake, "_cli", delete)
    if mode == "owned":
        target = fake.target()
        target.bookmark_key = key
        assert cloud._delete_owned(target, "existing")
    else:
        result = invoke("--profile", "test", "delete", "existing", "--yes")
        if mode == "refused":
            assert result.exit_code == 7 and not removed
            return
        assert result.exit_code == 0, result.output
        if mode == "workspace-error":
            assert "workspace home" in result.output and "private" not in result.output
            return
    assert removed == [f"{root}/{terminal}.json", root]


def _saved_codex(fake, *, stopped=True, title="Retry policy"):
    interactive_row = _persistent(stopped=stopped)
    fake.rows = [interactive_row]
    terminal, session = _bookmark(fake, interactive_row, "codex", title)
    claim = cloud_saved.claim_terminal(cloud_saved.namespace(interactive_row), "codex", session)
    return interactive_row, terminal, session, claim


def test_one_conversation_is_listed_once_whatever_terminal_holds_it(fake, monkeypatch):
    interactive(monkeypatch)
    row = _persistent(stopped=False)
    fake.rows = [row]
    first, session = _bookmark(fake, row, "codex", "Retry policy")
    # The same conversation reopened elsewhere saved under another terminal ID, and a running
    # terminal holds it as well.
    duplicate, _ = _bookmark(fake, row, "codex", "Retry policy (copy)")
    for record in fake.bookmarks.values():
        record["session"] = session
    live = _open_session(fake, "codex")
    fake.rows = [row | {"status": {"state": "SANDBOX_STATE_RUNNING"}}]
    fake.terminal_states = {live: "agent:0:Retry policy"}
    fake.terminal_metadata[live] = (
        json.dumps(["codex", cloud.DEFAULT_DIRECTORY, session]).encode().hex()
    )
    displayed = _picker(monkeypatch, None)
    assert invoke("--profile", "test", "resume").exit_code == 0
    assert list(displayed) == [live]


def test_live_codex_bookmark_hides_older_bookmarks_with_the_same_conversation(fake, monkeypatch):
    interactive(monkeypatch)
    row = _persistent(stopped=False)
    fake.rows = [row]
    live = _open_session(fake, "codex")
    _bookmark(fake, row, "codex", "Retry policy", terminal=live)
    _bookmark(fake, row, "codex", "Retry policy (older)")
    session = next(iter(fake.bookmarks.values()))["session"]
    for record in fake.bookmarks.values():
        record["session"] = session
    fake.terminal_states = {live: "agent:0:Retry policy"}
    fake.terminal_metadata[live] = (
        json.dumps(["codex", cloud.DEFAULT_DIRECTORY, None]).encode().hex()
    )
    displayed = _picker(monkeypatch, None)
    assert invoke("--profile", "test", "resume").exit_code == 0
    assert list(displayed) == [live]


def test_saved_conversation_without_a_live_copy_is_listed_once(fake, monkeypatch):
    interactive(monkeypatch)
    row = _persistent()
    fake.rows = [row]
    first, session = _bookmark(fake, row, "codex", "Retry policy")
    second, _ = _bookmark(fake, row, "codex", "Retry policy")
    for record in fake.bookmarks.values():
        record["session"] = session
    displayed = _picker(monkeypatch, None)
    assert invoke("--profile", "test", "resume").exit_code == 0
    assert len(displayed) == 1


def test_two_computers_reopening_one_conversation_name_the_same_terminal(fake, monkeypatch):
    interactive(monkeypatch)
    row, bookmark, session, claim = _saved_codex(fake)
    fake.transcripts[f"*-{session}.jsonl"] = "/saved/conversation.jsonl"
    commands = []
    for _ in range(2):  # Each computer picks the same listed conversation.
        fake.session_argv = None
        _picker(monkeypatch, bookmark)
        result = invoke("--profile", "test", "resume")
        assert result.exit_code == 0, result.output
        commands.append(fake.session_argv[-1])
    # Neither names the bookmark's own terminal, and both name the conversation's claim.
    assert all(claim in command and bookmark not in command for command in commands)


@pytest.mark.parametrize(
    ("agent", "options"),
    [
        ("claude", ["--resume"]),
        ("codex", ["--model", "resume", "resume"]),
        ("codex", ["resume", "--model", "some-model", "--all"]),
    ],
)
def test_explicit_native_resume_claims_the_conversation(fake, monkeypatch, agent, options):
    interactive(monkeypatch)
    row = _persistent(stopped=False)
    fake.rows = [row]
    session = str(uuid.uuid4())
    result = invoke("--profile", "test", "--id", "existing", agent, *options, session)
    assert result.exit_code == 0, result.output
    claim = cloud_saved.claim_terminal(cloud_saved.namespace(row), agent, session)
    assert claim in fake.session_argv[-1]


@_POSIX_ONLY
@_LINUX_ONLY
@pytest.mark.parametrize("previous_boot", [False, True])
def test_explicit_codex_claim_only_reopens_after_prior_boot(
    fake, monkeypatch, tmp_path, previous_boot
):
    interactive(monkeypatch)
    row = _persistent(stopped=False)
    fake.rows = [row]
    session = str(uuid.uuid4())
    claim = cloud_saved.claim_terminal(cloud_saved.namespace(row), "codex", session)
    attempt = uuid.uuid4().hex
    state = tmp_path / ".ug-cloud"
    state.mkdir()
    (state / f"{claim}.attempt").write_text(attempt)
    boot = (
        str(uuid.uuid4()) if previous_boot else Path("/proc/sys/kernel/random/boot_id").read_text()
    )
    (state / f"{claim}.{attempt}.started").write_text(boot)
    tmux = tmp_path / "tmux"
    tmux.write_text("#!/bin/sh\nexit 1\n")
    tmux.chmod(0o755)

    def remote(_target, _endpoint, command):
        return subprocess.check_output(
            ["bash", "-c", shlex.split(command)[2]],
            text=True,
            timeout=5,
            env={**os.environ, "HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin"},
        )

    with monkeypatch.context() as context:
        context.setattr(cloud, "remote_checked", remote)
        terminal_state = cloud._terminal_state(fake.target(), None, claim, managed=False)
    monkeypatch.setattr(cloud, "_terminal_state", lambda *_args, **_kwargs: terminal_state)
    result = invoke("--profile", "test", "--id", "existing", "codex", "resume", session)
    if previous_boot:
        assert result.exit_code == 0, result.output
        assert claim in fake.session_argv[-1]
    else:
        assert result.exit_code != 0 and fake.session_argv is None
        assert "may still be running" in plain(result.output)


@pytest.mark.parametrize("options", [["--model"], ["--last"], ["--unknown"]])
def test_codex_resume_does_not_claim_an_ambiguous_argument(fake, options):
    session = str(uuid.uuid4())
    target = fake.target()
    target.sandbox = "existing"
    _, _, selected, _ = cloud.choose_previous(target, "codex", [], ["resume", *options, session])
    assert selected is None


@pytest.mark.parametrize(
    ("agent", "resume_args"), [("claude", ["--resume"]), ("codex", ["resume"])]
)
def test_explicit_live_resume_points_to_picker_instead_of_dropping_id(
    fake, monkeypatch, agent, resume_args
):
    interactive(monkeypatch)
    row = _persistent(stopped=False)
    fake.rows = [row]
    session = str(uuid.uuid4())
    fake.terminal_status = _ok("live\n")
    result = invoke("--profile", "test", "--id", "existing", agent, *resume_args, session)
    assert result.exit_code != 0
    assert "ug cloud" in plain(result.output) and "resume" in plain(result.output)
    assert "without additional arguments" not in plain(result.output)
    assert fake.session_argv is None


def test_reopening_a_conversation_another_computer_is_running_attaches_to_it(fake, monkeypatch):
    interactive(monkeypatch)
    row, bookmark, session, claim = _saved_codex(fake, stopped=False)
    fake.transcripts[f"*-{session}.jsonl"] = "/saved/conversation.jsonl"
    asked = []
    original = fake.run

    def run(args, **kwargs):
        command = args[-1]
        if "has-session" in command:
            asked.append(command)
            return _ok("live\n" if claim in command else "ended\n")
        return original(args, **kwargs)

    monkeypatch.setattr(fake, "run", run)
    monkeypatch.setattr(cloud, "run", run)
    _picker(monkeypatch, bookmark)
    assert invoke("--profile", "test", "resume").exit_code == 0
    launched = fake.session_argv[-1]
    assert "attach-session" in launched and "new-session" not in launched


def test_a_restarted_sandbox_does_not_block_its_own_saved_conversation(fake, monkeypatch):
    interactive(monkeypatch)
    row, bookmark, session, claim = _saved_codex(fake)
    fake.transcripts[f"*-{session}.jsonl"] = "/saved/conversation.jsonl"
    fake.terminal_status = _ok("unconfirmed\n")  # The old terminal died with the stop.
    _picker(monkeypatch, bookmark)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert fake.started == ["existing"] and "new-session" in fake.session_argv[-1]


def _start_failing(fake, monkeypatch, *, message, then):
    cli = fake._cli

    def start(args):
        if args[1:3] == ["sandbox", "start"]:
            fake.started.append(args[3])
            fake.rows[0]["status"]["state"] = then
            return _ok(returncode=1, stderr=message)
        return cli(args)

    monkeypatch.setattr(fake, "_cli", start)


def test_losing_a_concurrent_restart_waits_for_the_sandbox(fake, monkeypatch):
    interactive(monkeypatch)
    row, bookmark, session, claim = _saved_codex(fake)
    fake.transcripts[f"*-{session}.jsonl"] = "/saved/conversation.jsonl"
    _start_failing(
        fake,
        monkeypatch,
        message="Sandbox 'existing' is already active (state: PENDING); call GetSandbox",
        then="SANDBOX_STATE_PENDING",
    )
    fake.sandbox_states = ["SANDBOX_STATE_PENDING", "SANDBOX_STATE_RUNNING"]
    monkeypatch.setattr(cloud.time, "sleep", lambda _: None)
    _picker(monkeypatch, bookmark)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert not fake.sandbox_states and fake.session_argv is not None


def test_a_restart_refused_for_quota_keeps_its_error_and_starts_nothing(fake, monkeypatch):
    interactive(monkeypatch)
    row, bookmark, session, claim = _saved_codex(fake)
    _start_failing(
        fake,
        monkeypatch,
        message="RESOURCE_EXHAUSTED: Sandbox quota exceeded",
        then="SANDBOX_STATE_STOPPED",
    )
    _picker(monkeypatch, bookmark)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 1 and "quota exceeded" in result.output
    assert fake.session_argv is None and fake.remote_commands == []


@pytest.mark.parametrize(
    "message",
    [
        "PERMISSION_DENIED: cannot start this Sandbox",
        "RESOURCE_EXHAUSTED: Sandbox quota exceeded",
        "INTERNAL_ERROR: provisioning failed",
    ],
)
def test_a_restart_error_is_not_hidden_by_another_start(fake, monkeypatch, message):
    interactive(monkeypatch)
    row, bookmark, session, claim = _saved_codex(fake)
    _start_failing(fake, monkeypatch, message=message, then="SANDBOX_STATE_PENDING")
    _picker(monkeypatch, bookmark)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 1 and message in plain(result.output)
    assert fake.session_argv is None and fake.remote_commands == []


def test_shortcut_to_a_stopped_sandbox_restarts_it_like_the_picker(fake, monkeypatch):
    interactive(monkeypatch)
    row = _persistent()
    fake.rows = [row]
    session = str(uuid.uuid4())
    cloud.atomic_write_json(
        cloud.session_path(fake.target(), "claude"), {"sandbox": "existing", "session": session}
    )
    fake.transcripts[f"{session}.jsonl"] = "/saved/conversation.jsonl"
    result = invoke("--profile", "test", "resume", "claude")
    assert result.exit_code == 0, result.output
    assert fake.started == ["existing"]


def test_saved_shortcut_reports_failed_sandbox_lookup(fake, monkeypatch):
    interactive(monkeypatch)
    row = _persistent(stopped=False)
    fake.rows = [row]
    cloud.atomic_write_json(
        cloud.session_path(fake.target(), "codex"),
        {
            "sandbox": "existing",
            "session": str(uuid.uuid4()),
            "saved": True,
            "key": cloud_saved.namespace(row),
        },
    )
    lookup = cloud.list_sandboxes
    calls = 0

    def list_then_fail(target):
        nonlocal calls
        calls += 1
        if calls == 1:
            return lookup(target)
        raise RuntimeError("Sandbox list unavailable")

    monkeypatch.setattr(cloud, "list_sandboxes", list_then_fail)
    result = invoke("--profile", "test", "resume", "codex")
    assert result.exit_code != 0
    assert "Sandbox list unavailable" in plain(result.output)
    assert "changed or no longer exists" not in plain(result.output)
    assert fake.session_argv is None


def test_exact_codex_resume_keeps_its_native_id_for_the_printed_shortcut(fake, monkeypatch):
    interactive(monkeypatch)
    row, bookmark, session, claim = _saved_codex(fake, stopped=False)
    fake.transcripts[f"*-{session}.jsonl"] = "/saved/conversation.jsonl"
    _picker(monkeypatch, bookmark)
    assert invoke("--profile", "test", "resume").exit_code == 0
    saved = cloud.read_json_safe(cloud.session_path(fake.target(), "codex"))
    assert saved["session"] == session and saved["saved"] is True and "opened_at" in saved
    fake.session_argv = None
    assert invoke("--profile", "test", "resume", "codex").exit_code == 0
    assert f"resume {session}" in fake.session_argv[-1] and "--last" not in fake.session_argv[-1]


def test_saved_codex_shortcut_reopens_and_keeps_its_claim(fake, monkeypatch):
    interactive(monkeypatch)
    row, bookmark, session, claim = _saved_codex(fake, stopped=False)
    fake.probe["wrapper_saved_sessions"] = True
    fake.transcripts[f"*-{session}.jsonl"] = "/saved/conversation.jsonl"
    _picker(monkeypatch, bookmark)
    assert invoke("--profile", "test", "resume").exit_code == 0
    assert "cloud-bookmark" in fake.session_argv[-1]
    fake.session_argv = None
    result = invoke("--profile", "test", "resume", "codex")
    assert result.exit_code == 0, result.output
    assert "cloud-bookmark" in fake.session_argv[-1]
    assert claim in fake.session_argv[-1] and f"resume {session}" in fake.session_argv[-1]


@_POSIX_ONLY
def test_a_vanished_project_directory_fails_instead_of_being_recreated(tmp_path):
    t = cloud.Target(WORKSPACE, None, None, str(tmp_path / "gone"))
    command = cloud.remote_command(t, ["true"], tty=False, require_directory=True)
    result = subprocess.run(
        ["/bin/bash", "-c", shlex.split(command)[2]], capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 1 and str(tmp_path / "gone") in result.stderr
    assert not (tmp_path / "gone").exists()


def test_unreadable_saved_sessions_with_nothing_listed_ask_before_a_local_shortcut(
    fake, monkeypatch
):
    interactive(monkeypatch)
    row = _persistent(stopped=False)
    fake.rows = [row]
    cloud.atomic_write_json(cloud.session_path(fake.target(), "codex"), {"sandbox": "existing"})
    monkeypatch.setattr(cloud, "_workspace_user", Mock(side_effect=RuntimeError("denied")))
    shown = {}

    def pick(prompt, options, **kwargs):
        shown.update(prompt=prompt, options=options)
        return None

    monkeypatch.setattr(cloud.ui, "prompt_for_selection", pick)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0 and shown["options"][0][0] == "codex"
    assert "saved sessions" in shown["prompt"] and fake.session_argv is None


def test_bookmark_listing_is_one_parallel_pass_under_one_deadline(fake, monkeypatch):
    rows = [_persistent(stopped=False) | {"name": f"sandboxes/box{i}"} for i in range(6)]
    fake.rows = rows
    monkeypatch.setattr(cloud, "_BOOKMARK_DEADLINE_SECONDS", 0.3)
    monkeypatch.setattr(cloud, "_workspace_user", lambda t, **kwargs: "test@example.org")
    release = threading.Event()
    started = []

    def slow(t, root, **kwargs):
        started.append(root)
        release.wait(5)
        return []

    monkeypatch.setattr(cloud, "_bookmark_files", slow)
    began = time.monotonic()
    records, failed = cloud._saved_sessions(fake.target(), rows)
    elapsed = time.monotonic() - began
    release.set()
    assert records == [] and failed and elapsed < 2
    assert len(started) >= 4  # Listed together, not one after another.


@_POSIX_ONLY
def test_bookmark_deadline_does_not_leave_a_cli_worker_blocking_exit(tmp_path):
    cli = tmp_path / "databricks"
    marker = tmp_path / "export-started"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys, time\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['current-user', 'me']:\n"
        "    print(json.dumps({'userName': 'test@example.org'}))\n"
        "elif args[:2] == ['workspace', 'list']:\n"
        "    print(json.dumps([{'object_type': 'FILE', 'size': 100, "
        "'path': args[2] + '/' + 'a' * 32 + '.json'}]))\n"
        "elif args[:2] == ['workspace', 'export']:\n"
        f"    pathlib.Path({str(marker)!r}).touch()\n"
        "    time.sleep(8)\n"
    )
    cli.chmod(0o755)
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import sys\n"
        "from ucode import cloud\n"
        "cloud.databricks_cli_path = lambda: sys.argv[1]\n"
        "cloud._BOOKMARK_DEADLINE_SECONDS = 2.0\n"
        "target = cloud.Target('https://test.cloud.databricks.com', None, None, '/tmp')\n"
        "row = {'name': 'sandboxes/existing', 'create_time': '2026-12-17T01:00:00Z', "
        "'spec': {'storage': {'persistence_enabled': True}}, "
        "'status': {'state': 'SANDBOX_STATE_RUNNING'}}\n"
        "records, failed = cloud._saved_sessions(target, [row])\n"
        "assert records == [] and failed\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-I", str(driver), str(cli)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        _, stderr = proc.communicate(timeout=6)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        pytest.fail("A timed-out bookmark export kept the process alive")
    assert marker.exists(), "The slow export did not start"
    assert proc.returncode == 0, stderr


def test_saved_picker_cancel_does_not_connect_or_start_compute(fake, monkeypatch):
    interactive(monkeypatch)
    row = _persistent()
    fake.rows = [row]
    terminal, _ = _bookmark(fake, row, "claude", "Bearer private-key")
    displayed = _picker(monkeypatch, None)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert list(displayed) == [terminal] and "private-key" not in displayed[terminal]
    assert fake.started == fake.created_names == fake.remote_commands == fake.deleted == []


def test_saved_picker_rechecks_sandbox_identity_before_start(fake, monkeypatch):
    interactive(monkeypatch)
    row = _persistent()
    fake.rows = [row]
    _bookmark(fake, row, "claude", "Migration")

    def pick(prompt, options, *, searchable):
        row["create_time"] = "2026-12-17T01:30:00Z"
        return options[0][0]

    monkeypatch.setattr(cloud.ui, "prompt_for_selection", pick)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 1 and "changed or no longer exists" in result.output
    assert fake.started == fake.remote_commands == fake.deleted == []


def test_saved_picker_never_substitutes_a_missing_codex_conversation(fake, monkeypatch):
    interactive(monkeypatch)
    row = _persistent(stopped=False)
    fake.rows = [row]
    terminal, _ = _bookmark(fake, row, "codex", "Retry policy")
    _picker(monkeypatch, terminal)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 1 and "No saved Codex conversation" in result.output
    assert fake.session_argv is None
    assert fake.started == fake.created_names == fake.deleted == []


def test_saved_picker_ignores_invalid_records_and_superseded_sandboxes(fake, monkeypatch):
    interactive(monkeypatch)
    row = _persistent()
    fake.rows = [row]
    _bookmark(fake, row | {"create_time": "older"}, "claude", "Previous Sandbox")
    _bookmark(fake, row, "unknown", "Unknown agent")
    _bookmark(fake, row, "claude", "Bad file", terminal="../outside")
    _bookmark(fake, row, "codex", "Bad UUID")
    list(fake.bookmarks.values())[-1]["session"] = "--last"
    displayed = _picker(monkeypatch, None)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 1 and "No active cloud sessions" in result.output
    assert not displayed and not fake.started and not fake.remote_commands


def _open_session(fake, agent, *, sid="existing", directory=cloud.DEFAULT_DIRECTORY):
    result = invoke("--profile", "test", "--id", sid, "--directory", directory, agent)
    assert result.exit_code == 0, result.output
    target = fake.target(directory=directory)
    terminal = cloud.read_json_safe(cloud.session_path(target, agent))["terminal"]
    fake.terminal_sandboxes[terminal] = (sid,)
    return terminal


@pytest.mark.parametrize("denied", [True, False])
def test_live_session_wins_even_if_bookmark_storage_fails(fake, monkeypatch, denied):
    interactive(monkeypatch)
    row = _persistent(stopped=False)
    fake.rows = [row]
    fake.probe["wrapper_saved_sessions"] = True
    terminal = _open_session(fake, "codex")
    assert "cloud-bookmark" in fake.session_argv[-1]
    _bookmark(fake, row, "codex", "Stale title", terminal=terminal)
    other, _ = _bookmark(fake, row, "claude", "Migration")
    if denied:
        monkeypatch.setattr(
            cloud, "_workspace_cli", Mock(side_effect=RuntimeError("private details"))
        )
    fake.terminal_states = {terminal: "agent:0:Live title"}
    fake.terminal_status = _ok("live\n")
    displayed = _picker(monkeypatch, terminal)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert list(displayed) == ([terminal] if denied else [terminal, other])
    assert "Live title" in displayed[terminal] and "Stale title" not in displayed[terminal]
    assert "private details" not in result.output
    assert "attach-session" in fake.session_argv[-1] and not fake.started


@pytest.mark.parametrize("agent, other", [("claude", "codex"), ("codex", "claude")])
def test_bare_resume_picks_exact_terminal_across_agents_and_directories(
    fake, monkeypatch, agent, other
):
    interactive(monkeypatch)
    # Two launches overwrite the same latest shortcut, even when sharing a Sandbox.
    first = _open_session(fake, agent, directory="/src/app")
    second = _open_session(fake, agent, directory="/src/app")
    third = _open_session(fake, other, sid="other")
    fake.rows = [_running("existing"), _running("other")]
    fake.terminal_states = {
        first: "agent:0:Fix birthday reminders",
        second: "agent:1:Fix birthday reminders",
        third: "agent:1:Review calendar invites",
    }
    fake.terminal_status = _ok("live\n")
    displayed = _picker(monkeypatch, first)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert set(displayed) == {first, second, third}
    assert next(iter(displayed)) == first  # Prefer the disconnected task over an attached one.
    assert "Fix birthday reminders" in displayed[first] and "detached" in displayed[first]
    assert "Fix birthday reminders" in displayed[second] and "attached" in displayed[second]
    assert first[:8] in displayed[first] and second[:8] in displayed[second]
    assert "Review calendar invites" in displayed[third]
    assert "Claude Code" in str(displayed) and "Codex" in str(displayed)
    assert sum("list-panes" in command for command in fake.remote_commands) == 2
    script = fake.session_argv[-1]
    assert first in script and "attach-session" in script and "mkdir" not in script
    assert second not in script and third not in script
    assert fake.created_names == fake.deleted == []
    saved = cloud.read_json_safe(cloud.session_path(fake.target(directory="/src/app"), agent))
    assert saved["terminal"] == first


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_picker_discovers_sessions_with_an_empty_cache(fake, monkeypatch, tmp_path, agent):
    interactive(monkeypatch)
    directory = "/src/a project: #1's tests"
    first = _open_session(fake, agent, directory=directory)
    saved = cloud.read_json_safe(cloud.session_path(fake.target(directory=directory), agent))
    second = _open_session(fake, "codex" if agent == "claude" else "claude", sid="other")
    fake.rows = [_running("existing"), _running("other")]
    fake.terminal_states = {first: "agent:0:Fix reminders", second: "agent:1:Check invites"}
    fake.terminal_status = _ok("live\n")

    # Another machine has the same Databricks identity but no launcher state.
    monkeypatch.setattr(cloud, "SESSION_DIR", tmp_path / "second-device")
    assert not cloud.SESSION_DIR.exists()
    displayed = _picker(monkeypatch, first)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert list(displayed) == [first, second]
    assert "Claude Code" in str(displayed) and "Codex" in str(displayed)
    assert first in fake.session_argv[-1] and second not in fake.session_argv[-1]
    assert "attach-session" in fake.session_argv[-1] and "new-session" not in fake.session_argv[-1]
    cached = cloud.read_json_safe(cloud.session_path(fake.target(directory=directory), agent))
    # Reopening a session refreshes when it was last opened, and nothing else.
    assert cached["opened_at"] >= saved["opened_at"]
    assert {k: v for k, v in cached.items() if k != "opened_at"} == {
        k: v for k, v in saved.items() if k != "opened_at"
    }
    assert fake.created_names == fake.deleted == []


def test_picker_prefers_remote_details_and_ignores_invalid_metadata(fake, monkeypatch):
    interactive(monkeypatch)
    terminal = _open_session(fake, "claude", directory="/real")
    invalid = _open_session(fake, "codex", directory="/real")
    fake.rows = [_running("existing")]
    fake.terminal_states = {terminal: "agent:0:Active", invalid: "agent:1:Wrong"}
    fake.terminal_metadata[invalid] = json.dumps(["codex", "relative", None]).encode().hex()
    target = fake.target(directory="/real")
    # Neither a stale directory nor a previously valid cache entry overrides remote metadata.
    cloud.atomic_write_json(
        cloud.session_path(target, "codex"),
        {"terminal": terminal, "sandbox": "existing", "agent": "codex", "directory": "/old"},
    )
    fake.session_argv = None
    displayed = _picker(monkeypatch, None)
    result = invoke("--profile", "test", "--directory", "/real", "resume")
    assert result.exit_code == 0, result.output
    assert list(displayed) == [terminal] and "Claude Code" in displayed[terminal]
    assert fake.session_argv is None


def test_picker_keeps_matching_terminal_ids_separate_across_sandboxes(fake, monkeypatch):
    interactive(monkeypatch)
    terminal = uuid.uuid4().hex
    fake.rows = [_running("existing"), _running("other")]
    fake.terminal_states = {terminal: "agent:0:Same title"}
    fake.terminal_status = _ok("live\n")
    fake.terminal_sandboxes[terminal] = ("existing", "other")
    fake.terminal_metadata[terminal] = json.dumps(["codex", "/src", None]).encode().hex()

    def choose_other(prompt, options, *, searchable):
        assert len(options) == 2
        return next(key for key, label in options if "other" in label)

    monkeypatch.setattr(cloud.ui, "prompt_for_selection", choose_other)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert fake.session_argv[-2].endswith("@sandbox-other")


def test_picker_filters_unavailable_sessions_and_cancels_without_attaching(fake, monkeypatch):
    interactive(monkeypatch)
    active = _open_session(fake, "claude")
    ended = _open_session(fake, "codex")
    stopped = _open_session(fake, "claude", sid="stopped")
    gone = _open_session(fake, "claude", sid="deleted")
    elsewhere = _open_session(fake, "codex", directory="/src")
    fake.rows = [
        _running("existing"),
        {"name": "sandboxes/stopped", "status": {"state": "SANDBOX_STATE_STOPPED"}},
    ]
    fake.terminal_states = dict.fromkeys((active, stopped, gone, elsewhere), "agent:1:")
    fake.session_argv = None
    displayed = _picker(monkeypatch, None)
    result = invoke("--profile", "test", "--directory", cloud.DEFAULT_DIRECTORY, "resume")
    assert result.exit_code == 0, result.output
    assert list(displayed) == [active]
    assert fake.probed_sandboxes == ["existing"]
    assert ended not in displayed and elsewhere not in displayed
    assert fake.session_argv is None and fake.created_names == fake.deleted == []


def test_picker_does_not_open_latest_when_selected_terminal_ends(fake, monkeypatch):
    interactive(monkeypatch)
    terminal = _open_session(fake, "codex")
    second = _open_session(fake, "codex")
    fake.rows = [_running("existing")]
    fake.terminal_states = {terminal: "agent:0:", second: "agent:1:"}
    _picker(monkeypatch, terminal)
    fake.session_argv = None
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 1
    assert "selected session has ended" in result.output
    assert fake.session_argv is None
    assert cloud.read_json_safe(cloud.session_path(fake.target(), "codex"))["terminal"] == second


def test_picker_ignores_a_login_banner_but_not_a_missing_completion_marker(fake, monkeypatch):
    interactive(monkeypatch)
    terminal = _open_session(fake, "codex")
    fake.rows = [_running("existing")]
    fake.terminal_states = {terminal: "agent:0:Retry policy"}
    fake.login_banner = "Welcome to the Sandbox\nlast login: yesterday\n"
    displayed = _picker(monkeypatch, None)
    assert invoke("--profile", "test", "resume").exit_code == 0
    assert list(displayed) == [terminal]
    # Output cut short before the marker is a failed lookup, not an empty list. The shortcut
    # saved on this computer is then offered, not opened.
    fake.terminal_states = {terminal: "garbled"}
    fake.session_argv = None
    shown = _stub_pick(monkeypatch, None)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert "existing" in shown["prompt"] and fake.session_argv is None


def test_picker_skips_a_cached_terminal_saved_under_another_profile(fake, monkeypatch):
    interactive(monkeypatch)
    fake.rows = [_running("existing")]
    t = fake.target()
    terminal = uuid.uuid4().hex
    data = {"agent": "codex", "directory": t.directory, "sandbox": "existing", "terminal": terminal}
    fake.terminal_states = {terminal: "agent:0:"}
    t.profile = "other"
    cloud.atomic_write_json(cloud.session_path(t, "codex"), data)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 1 and "No active cloud sessions" in result.output
    assert fake.probed_sandboxes == ["existing"] and fake.session_argv is None


@pytest.mark.parametrize("newest", ["codex", "claude", "deleted"])
def test_bare_resume_falls_back_to_latest_existing_shortcut(fake, monkeypatch, newest):
    interactive(monkeypatch)
    target, session = _save_claude_pointer(fake)
    cloud.atomic_write_json(
        cloud.session_path(target, "claude"),
        {"sandbox": "existing", "session": session, "opened_at": "2026-12-01"},
    )
    cloud.atomic_write_json(
        cloud.session_path(target, "codex"),
        {
            "sandbox": "deleted" if newest == "deleted" else "existing",
            "opened_at": "2026-11-01" if newest == "claude" else "2026-12-02",
        },
    )
    result = invoke("--profile", "test", "--directory", target.directory, "resume")
    assert result.exit_code == 0, result.output
    assert ("resume --last" if newest == "codex" else f"--resume {session}") in fake.session_argv[
        -1
    ]
    assert fake.created_names == []


def test_bare_resume_without_tty_uses_existing_interactive_guard(fake, monkeypatch):
    interactive(monkeypatch, False)
    target, _ = _save_claude_pointer(fake)
    fake.rows = [_running("existing")]
    result = invoke("--profile", "test", "--directory", target.directory, "resume")
    assert result.exit_code == 2 and "Interactive launch needs a terminal" in result.output
    assert fake.probed_sandboxes == [] and fake.session_argv is None


def test_lost_script_connection_prints_transcript_shortcut(fake, monkeypatch):
    interactive(monkeypatch)
    original = fake._probe

    def script_only(command):
        return _ok("UG_TERMINAL=script\n" + original(command).stdout)

    monkeypatch.setattr(fake, "_probe", script_only)
    fake.session_returncode = 255
    result = invoke("--profile", "test", "codex")
    assert "Live resume unavailable" in result.output
    assert "Resume: ug cloud --profile test resume codex" in result.output
    assert "new-session" not in fake.session_argv[-1]
    assert cloud.read_json_safe(cloud.session_path(fake.target(), "codex"))["terminal"] is None


def test_picker_keeps_reachable_sessions_when_another_probe_fails(fake, monkeypatch):
    interactive(monkeypatch)
    # Recover a terminal saved by the pre-picker launcher.
    first = uuid.uuid4().hex
    cloud.atomic_write_json(
        cloud.session_path(fake.target(), "claude"), {"sandbox": "existing", "terminal": first}
    )
    second = _open_session(fake, "codex", sid="other")
    fake.rows = [_running("existing"), _running("other")]
    fake.terminal_states = {first: "agent:0:", second: "unexpected token=sensitive"}
    displayed = _picker(monkeypatch, None)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert list(displayed) == [first]
    assert "other" in result.output and "sensitive" not in result.output


def _stub_pick(monkeypatch, answer=None):
    """A picker double that records the prompt and options, then answers with ``answer``."""
    shown = {}

    def pick(prompt, options, **kwargs):
        shown.update(prompt=prompt, options=options, kwargs=kwargs)
        return answer(options) if callable(answer) else answer

    monkeypatch.setattr(cloud.ui, "prompt_for_selection", pick)
    return shown


def _unreachable_other(fake):
    """A shortcut in `existing` and a running Sandbox `other` whose probe returns garbage."""
    terminal = _open_session(fake, "codex")
    fake.rows = [_running("existing"), _running("other")]
    fake.terminal_states = {"f" * 32: "garbage"}
    fake.terminal_sandboxes["f" * 32] = ("other",)
    fake.session_argv = None
    return terminal


def test_unreachable_sandbox_offers_the_local_shortcut_instead_of_blocking(fake, monkeypatch):
    interactive(monkeypatch)
    _unreachable_other(fake)
    shown = _stub_pick(monkeypatch, lambda options: options[0][0])
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert "other" in shown["prompt"] and "sensitive" not in shown["prompt"]
    assert [value for value, _ in shown["options"]] == ["codex"]
    assert "resume --last" in fake.session_argv[-1]
    assert fake.created_names == fake.deleted == []


def test_declining_the_local_shortcut_after_a_failed_probe_starts_nothing(fake, monkeypatch):
    interactive(monkeypatch)
    _unreachable_other(fake)
    _stub_pick(monkeypatch, None)
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert fake.session_argv is None and fake.created_names == fake.deleted == []


def test_failed_probe_without_a_local_shortcut_still_stops(fake, monkeypatch):
    interactive(monkeypatch)
    fake.rows = [_running("other")]
    fake.terminal_states = {"f" * 32: "garbage"}
    fake.terminal_sandboxes["f" * 32] = ("other",)
    shown = _stub_pick(monkeypatch, "codex")
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 1 and "Could not check sessions in other" in result.output
    assert not shown and fake.session_argv is None


def test_bare_resume_follows_real_launch_order_not_agent_order(fake, monkeypatch):
    """Two real launches write the shortcuts; the later one wins whichever agent it is."""
    interactive(monkeypatch)
    for agent in ("claude", "codex", "claude", "codex"):
        assert invoke("--profile", "test", "--id", "existing", agent).exit_code == 0
        session = cloud.read_json_safe(cloud.session_path(fake.target(), "claude"))["session"]
        fake.transcripts[f"{session}.jsonl"] = "/saved/conversation.jsonl\n"
        assert "opened_at" in cloud.read_json_safe(cloud.session_path(fake.target(), agent))
        fake.rows = [_running("existing")]
        fake.session_argv = None
        assert invoke("--profile", "test", "resume").exit_code == 0
        expected = "resume --last" if agent == "codex" else f"--resume {session}"
        assert expected in fake.session_argv[-1], agent


def test_bare_resume_orders_records_from_before_opened_at_by_file_time(fake, monkeypatch):
    interactive(monkeypatch)
    target, session = _save_claude_pointer(fake)
    claude, codex = (cloud.session_path(target, agent) for agent in ("claude", "codex"))
    cloud.atomic_write_json(codex, {"sandbox": "existing"})
    os.utime(claude, (1_700_000_000, 1_700_000_000))
    os.utime(codex, (1_700_000_100, 1_700_000_100))
    assert invoke("--profile", "test", "--directory", target.directory, "resume").exit_code == 0
    assert "resume --last" in fake.session_argv[-1]
    # Reopening rewrote the record with a timestamp; restore the old shape.
    cloud.atomic_write_json(codex, {"sandbox": "existing"})
    os.utime(claude, (1_700_000_000, 1_700_000_000))
    os.utime(codex, (1_600_000_000, 1_600_000_000))
    assert invoke("--profile", "test", "--directory", target.directory, "resume").exit_code == 0
    assert f"--resume {session}" in fake.session_argv[-1]


def test_picker_search_matches_the_end_of_a_long_title_that_display_clips(fake, monkeypatch):
    import questionary

    interactive(monkeypatch)
    terminal = _open_session(fake, "codex")
    title = "Review the quarterly reminders " + "very long middle " * 5 + "ENDING-MARKER"
    fake.rows = [_running("existing")]
    fake.terminal_states = {terminal: f"agent:0:{title}"}
    shown = _stub_pick(monkeypatch, None)
    assert invoke("--profile", "test", "resume").exit_code == 0
    [(_, label)] = shown["options"]
    assert "…" in label and "ENDING-MARKER" not in str(label)
    control = questionary.prompts.common.InquirerControl(
        [questionary.Choice(title=label, value="x")]
    )
    control.search_filter = "ending-marker"
    assert control.filtered_choices and control.found_in_search


def test_saved_picker_search_matches_the_full_sanitized_title(fake, monkeypatch):
    import questionary

    interactive(monkeypatch)
    row = _persistent(stopped=False)
    fake.rows = [row]
    title = "Review " + "long middle " * 10 + "ENDING-MARKER"
    _bookmark(fake, row, "claude", title)
    shown = _stub_pick(monkeypatch, None)
    assert invoke("--profile", "test", "resume").exit_code == 0
    [(_, label)] = shown["options"]
    assert "…" in label and "ENDING-MARKER" not in str(label)
    control = questionary.prompts.common.InquirerControl(
        [questionary.Choice(title=label, value="x")]
    )
    control.search_filter = "ending-marker"
    assert control.filtered_choices and control.found_in_search


@pytest.mark.parametrize(
    "agent, automatic, renamed",
    [
        ("claude", "✳ Leap year reminder test", "✳ Review: birthday reminders"),
        ("codex", "Add invite regression test | project", "Review: birthday reminders | project"),
    ],
)
def test_picker_reads_live_agent_title_and_follows_rename(
    fake, monkeypatch, agent, automatic, renamed
):
    interactive(monkeypatch)
    terminal = _open_session(fake, agent)
    fake.rows = [_running("existing")]
    fake.terminal_states[terminal] = f"agent:0:{automatic}"
    displayed = _picker(monkeypatch, None)
    assert invoke("--profile", "test", "resume").exit_code == 0
    assert displayed[terminal].startswith(
        automatic.removeprefix("✳ ").removesuffix(" | project") + " · "
    )
    fake.terminal_states[terminal] = f"agent:0:{renamed}"
    fake.terminal_status = _ok("live\n")
    assert invoke("--profile", "test", "resume").exit_code == 0
    assert displayed[terminal].startswith("Review: birthday reminders · ")
    assert terminal in fake.session_argv[-1] and "birthday reminders" not in fake.session_argv[-1]
    for path in cloud.SESSION_DIR.rglob("*.json"):
        assert "birthday reminders" not in path.read_text()


@pytest.mark.parametrize("title", ["", "✳ Claude Code", "project", "ignored\x1b[2J", "a\u202eb"])
def test_picker_uses_sandbox_id_for_generic_or_unsafe_title(title):
    saved = {"sandbox": "existing", "agent": "claude", "directory": "/home/project"}
    state = cloud._TerminalState(True, title, 1)
    assert cloud._session_label(saved, state, shared=False).startswith("existing · Claude Code")


def test_picker_does_not_save_prompts_or_show_secrets_in_titles(fake, monkeypatch):
    interactive(monkeypatch)
    fake.terminal_status = _ok("live\n")
    result = invoke("--profile", "test", "--id", "existing", "claude", "private-prompt")
    assert result.exit_code == 0, result.output
    terminal = cloud.read_json_safe(cloud.session_path(fake.target(), "claude"))["terminal"]
    fake.rows = [_running("existing")]
    fake.terminal_states[terminal] = "agent:1:Check token=sensitive"
    displayed = _picker(monkeypatch, None)
    assert invoke("--profile", "test", "resume").exit_code == 0
    assert "Check" in displayed[terminal] and "sensitive" not in displayed[terminal]
    assert "private-prompt" not in bytes.fromhex(fake.terminal_metadata[terminal]).decode()
    for path in cloud.SESSION_DIR.rglob("*.json"):
        assert "private-prompt" not in path.read_text()


@pytest.mark.parametrize("cache_writable", [True, False])
def test_lost_connection_hint_opens_picker_instead_of_another_latest_terminal(
    fake, monkeypatch, cache_writable
):
    interactive(monkeypatch)
    if not cache_writable:
        monkeypatch.setattr(cloud, "atomic_write_json", Mock(side_effect=OSError("read-only")))
    fake.session_returncode = 255
    result = invoke("--profile", "test", "codex")
    assert "Resume: ug cloud --profile test resume\n" in result.output


def test_resume_subcommand_forwards_remaining_arguments_to_the_agent(fake, monkeypatch):
    interactive(monkeypatch)
    target = fake.target()
    cloud.atomic_write_json(cloud.session_path(target, "codex"), {"sandbox": "existing"})
    fake.rows = [{"name": "sandboxes/existing"}]
    result = invoke("--profile", "test", "resume", "codex", "--model", "m")
    assert result.exit_code == 0, result.output
    assert "resume --last --model m" in fake.session_argv[-1]


# Spellings that never shipped are refused; --sandbox after the agent name is the agent's option.


def test_sandbox_after_agent_name_goes_to_the_agent(fake, monkeypatch):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", "codex", "--sandbox", "read-only", "exec", "hi")
    assert result.exit_code == 0, result.output
    assert len(fake.created_names) == 1
    assert "--sandbox read-only exec hi" in fake.child_commands[-1]


@pytest.mark.parametrize(
    "argv",
    [
        ["--sandbox", "existing", "claude", "-p", "hi"],
        ["--resume", "codex"],
        ["--resume", "list"],
        ["ssh", "test-sbx"],
    ],
    ids=["sandbox-flag", "resume-flag", "resume-flag-before-list", "ssh-command"],
)
def test_unshipped_spellings_are_refused_before_any_sandbox_work(fake, monkeypatch, argv):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", *argv)
    assert result.exit_code != 0
    assert fake.created_names == [] and fake.child_commands == []
    assert fake.session_argv is None and fake.exec_argv is None


def test_shell_opens_in_the_agent_directory_with_login_shell(fake, monkeypatch):
    """The shell must land where the agent's files are, not in the home directory."""
    handoff = Mock()
    monkeypatch.setattr(cloud, "exec_or_spawn", handoff)
    result = invoke("--profile", "test", "--directory", "/custom project", "shell", "test-sbx")
    assert result.exit_code == 0, result.output
    argv = handoff.call_args.args[0]
    assert argv[0] == SSH and "-tt" in argv
    script = shlex.split(argv[-1])[2]
    assert script.startswith("cd -- '/custom project' 2>/dev/null || cd --; exec")
    assert '"${SHELL:-/bin/bash}" -l' in script


@_POSIX_ONLY
def test_shell_keeps_tunnel_errors_on_stderr(fake, monkeypatch, tmp_path):
    tunnel = tmp_path / "failing-tunnel"
    tunnel.write_text("#!/bin/sh\nprintf 'Sandbox not found\\n' >&2\nexit 1\n")
    tunnel.chmod(0o700)
    config = G_CONFIG.replace(
        "databricks sandbox ssh test-sbx --proxy --profile test", shlex.quote(str(tunnel))
    )
    monkeypatch.setattr(cloud, "checked", lambda _target, _args, **kwargs: config)
    result = invoke("--profile", "test", "shell", "test-sbx")
    assert result.exit_code == 0, result.output
    proxy = next(arg.split("=", 1)[1] for arg in fake.exec_argv if arg.startswith("ProxyCommand="))
    error = subprocess.run(["/bin/sh", "-c", proxy], capture_output=True, text=True, timeout=10)
    assert error.returncode == 1
    assert "Sandbox not found" in error.stderr


def test_detached_launch_not_misclassified(fake):
    result = invoke("--profile", "test", "claude", "--bg")
    assert result.exit_code != 0
    assert "not supported" in result.output
    assert fake.child_commands == []


def test_leading_passthrough_separator_is_not_a_flag(fake, monkeypatch):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", "codex", "--", "--model", "m", "exec", "hello")
    assert result.exit_code == 0, result.output
    assert "exec" in remote_argv(fake.child_commands[0])


def test_prompt_text_after_separator_is_not_rejected_as_a_nested_flag(fake, monkeypatch):
    """L4a: `--background` after `--` is prompt text, so the launch is not refused."""
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", "codex", "exec", "--", "--background")
    assert result.exit_code == 0, result.output
    assert "--background" in remote_argv(fake.child_commands[0])


def test_nested_cloud_flag_before_separator_is_rejected(fake):
    result = invoke("--profile", "test", "claude", "--cloud", "-p", "hi")
    assert result.exit_code != 0
    assert "not supported" in result.output
    assert fake.child_commands == []


@pytest.mark.parametrize(
    "args",
    [
        ["--model", "example-model", "exec", "hello"],
        ["--model=example-model", "e", "hello"],
        ["-m", "example-model", "review", "--uncommitted"],
        ["-mexample-model", "exec", "hello"],
        ["-c", 'model="example-model"', "--search", "exec", "hello"],
        ["--config=model=example-model", "exec", "hello"],
        ["--profile", "exec", "--enable", "review", "exec", "hello"],
        ["--provider", "catalog.schema.provider", "--skip-preflight", "exec", "hello"],
        ["--model-location", "catalog.schema", "--disable-smart-routing", "exec", "hello"],
        ["--sandbox", "workspace-write", "--cd", "/tmp/project", "exec", "hello"],
    ],
)
def test_codex_options_before_command_keep_headless_transport(fake, monkeypatch, args):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", "codex", *args)
    assert result.exit_code == 0, result.output
    assert remote_argv(fake.child_commands[0])[-len(args) :] == args
    assert fake.created_persistence == [False]
    assert fake.deleted == ["test-sbx"]


@pytest.mark.parametrize(
    "args",
    [
        ["--model", "exec"],
        ["--profile", "review"],
        ["--model", "example-model", "--", "review"],
    ],
)
def test_codex_option_values_and_prompts_do_not_become_headless_commands(fake, args):
    result = invoke("--profile", "test", "codex", *args)
    assert result.exit_code != 0
    assert "Interactive launch needs a terminal" in result.output
    assert fake.child_commands == []


@pytest.mark.parametrize(
    ("args", "command"),
    [
        (["exec", "hello"], "exec"),
        (["e", "hello"], "e"),
        (["review", "--uncommitted"], "review"),
        (["--model", "m", "exec"], "exec"),
        (["-mm", "exec"], "exec"),
        (["-cmodel=x", "resume", "--last"], "resume"),
        (["--config=model=x", "fork"], "fork"),
        (["--search", "--oss", "exec"], "exec"),
        (["--image", "review", "help", "-m", "m", "exec"], "exec"),
        (["--image", "-", "review", "-m", "m", "exec"], "exec"),
        (["--image", "review", "exec"], None),
        (["--image", "review", "-m", "m", "exec"], "exec"),
        (["--image=review", "exec"], "exec"),
        (["-ireview", "exec"], "exec"),
        (["-i", "a.png", "b.png", "--search", "resume"], "resume"),
        (["--image", "a.png", "b.png"], None),
        (["--image=a.png", "resume", "--last"], "resume"),
        (["-i=a.png", "fork"], "fork"),
        (["--model", "exec"], None),
        (["--profile", "review", "Explain this code"], "Explain this code"),
        (["--model", "m", "--", "review"], None),
        (["--", "exec"], None),
        (["--unknown", "exec"], None),
        ([], None),
    ],
)
def test_codex_command_locates_first_native_command(args, command):
    assert cloud.codex_command(args) == command


@pytest.mark.parametrize(
    ("args", "headless"),
    [
        (["-p", "hi"], True),
        (["--print=hi"], True),
        (["--model", "opus"], False),
        # A leading separator is only a passthrough marker, so the agent still sees -p.
        (["--", "-p", "hi"], True),
        # After a prompt, `--` ends the options: a later -p is prompt text.
        (["hi", "--", "-p"], False),
    ],
)
def test_claude_print_flag_is_detected_only_before_separator(fake, monkeypatch, args, headless):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", "claude", *args)
    if headless:
        assert result.exit_code == 0, result.output
        assert fake.child_commands
    else:
        assert result.exit_code != 0
        assert fake.child_commands == []


def test_codex_terminal_hint_is_actionable_for_ambiguous_options(fake):
    result = invoke("--profile", "test", "codex", "--unknown-option", "exec")
    assert result.exit_code != 0
    assert "ug cannot tell whether an unknown option" in result.output


def test_claude_fork_does_not_overwrite_saved_resume_pointer(fake, monkeypatch):
    interactive(monkeypatch)
    target = fake.target()
    previous = {"sandbox": "previous", "session": "12345678-1234-1234-1234-123456789abc"}
    cloud.atomic_write_json(cloud.session_path(target, "claude"), previous)
    fake.rows = [{"name": "sandboxes/previous"}]
    result = invoke(
        "--profile",
        "test",
        "--id",
        "previous",
        "claude",
        "--resume",
        "12345678-1234-1234-1234-123456789abc",
        "--fork-session",
    )
    assert result.exit_code == 0, result.output
    assert cloud.read_json_safe(cloud.session_path(target, "claude")) == previous


def test_claude_fork_does_not_print_a_shortcut_with_the_original_id(fake, monkeypatch):
    interactive(monkeypatch)
    result = invoke(
        "--profile",
        "test",
        "--id",
        "existing",
        "claude",
        "--resume",
        "12345678-1234-1234-1234-123456789abc",
        "--fork-session",
    )
    assert result.exit_code == 0, result.output
    assert "resume claude" not in result.output
    assert "ug cloud --profile test --id existing claude --continue" in result.output


# Authentication repair.


@pytest.mark.parametrize("configured", [True, False])
def test_remote_auth_repairs_only_an_unconfigured_sandbox(fake, configured):
    fake.probe = dict(MODERN_PAYLOAD, configured=configured)
    fake.probe["workspace"] = "https://test.cloud.databricks.com" if configured else None
    if not configured:
        fake.probe_after_configure = dict(MODERN_PAYLOAD)
    target = fake.target()
    endpoint = cloud.ssh_endpoint(target, "test-sbx")
    status = cloud.remote_status(target, endpoint)
    cloud.ensure_remote_auth(target, endpoint, "claude", status)
    assert bool(fake.configure_commands) is (not configured)
    if fake.configure_commands:
        assert "--profile DEFAULT --agents claude --use-pat" in fake.configure_commands[0]
        assert "local-user" not in fake.configure_commands[0]
        assert "auth login" not in fake.configure_commands[0]


def test_sandbox_auth_repair_skips_machine_wide_writes(fake):
    """A non-tty ssh cannot answer sudo, so the repair must never reach ug's machine-wide step."""
    fake.probe = dict(MODERN_PAYLOAD, configured=False, workspace=None)
    fake.probe_after_configure = dict(MODERN_PAYLOAD)
    target = fake.target()
    endpoint = cloud.ssh_endpoint(target, "test-sbx")
    status = cloud.remote_status(target, endpoint)
    cloud.ensure_remote_auth(target, endpoint, "claude", status)
    assert len(fake.configure_commands) == 1
    assert "UG_SKIP_OS_SETTINGS=1" in fake.configure_commands[0]


def test_missing_remote_credential_blocks_agent_launch(fake):
    fake.credentials_missing = True
    target = fake.target()
    endpoint = cloud.ssh_endpoint(target, "test-sbx")
    status = cloud.remote_status(target, endpoint)
    with pytest.raises(RuntimeError, match="Remote browser login will not be started"):
        cloud.ensure_remote_auth(target, endpoint, "claude", status)
    assert fake.configure_commands == []


def test_auth_saved_for_another_workspace_is_not_overwritten(fake):
    fake.probe = dict(
        MODERN_PAYLOAD, configured=False, workspace="https://other.cloud.databricks.com"
    )
    target = fake.target()
    endpoint = cloud.ssh_endpoint(target, "test-sbx")
    status = cloud.remote_status(target, endpoint)
    with pytest.raises(RuntimeError, match="will not overwrite"):
        cloud.ensure_remote_auth(target, endpoint, "claude", status)
    assert fake.configure_commands == []


def test_auth_with_another_profile_on_same_workspace_fails_closed(fake):
    """N5: launching under another profile could start a remote browser login; refuse it."""
    fake.probe = dict(MODERN_PAYLOAD, configured=False, profile="OAUTH")
    target = fake.target()
    endpoint = cloud.ssh_endpoint(target, "test-sbx")
    status = cloud.remote_status(target, endpoint)
    with pytest.raises(RuntimeError, match="different profile or authentication mode"):
        cloud.ensure_remote_auth(target, endpoint, "claude", status)
    assert fake.configure_commands == []


def test_failed_remote_auth_repair_does_not_proceed(fake):
    fake.probe = dict(MODERN_PAYLOAD, configured=False, workspace=None)
    target = fake.target()
    endpoint = cloud.ssh_endpoint(target, "test-sbx")
    status = cloud.remote_status(target, endpoint)
    with pytest.raises(RuntimeError, match="did not save"):
        cloud.ensure_remote_auth(target, endpoint, "claude", status)


# Remote startup: modern probe, quiet mode, compatibility path, and version skew.


def test_modern_sandbox_starts_with_quiet_startup_and_absolute_ug(fake, monkeypatch):
    interactive(monkeypatch)
    invoke("--profile", "test", "claude")
    script = fake.session_argv[-1]
    assert "UCODE_QUIET_STARTUP=1" in script
    assert "/usr/local/bin/ug claude --workspace" in script


def test_headless_stdout_holds_only_the_agent_output(fake, monkeypatch, capsys):
    """L2/L3: launcher and remote-setup diagnostics go to stderr, never to headless stdout.
    The runner mixes the streams, so this drives launch() directly under capsys."""
    interactive(monkeypatch, False)
    fake.legacy_image = True
    fake.probe = dict(MODERN_PAYLOAD, configured=False, workspace=None, profile=None)
    fake.probe_after_configure = dict(MODERN_PAYLOAD)
    cloud.launch(
        SimpleNamespace(obj=(None, "test", None, "/tmp/project"), args=["-p", "hi"]), "claude"
    )
    out, err = capsys.readouterr()
    # The agent's output stream stays clean: diagnostics, the legacy-image warning and the
    # repair's captured ug configure output never reach it.
    assert out == ""
    assert "predates ug cloud-probe" in err
    assert "Deleted Sandbox test-sbx" in err
    assert fake.configure_commands


def test_legacy_adapter_sends_surviving_output_to_stderr(capsys):
    """L3: on a legacy image, diagnostics the adapter does not filter go to stderr, so a
    headless launch's stdout belongs to the agent alone."""
    console = cloud_remote.StartupConsole(Mock())
    console.print("[bold yellow]![/bold yellow] Preserving web_search: review it.")
    console.print("[bold yellow]![/bold yellow] Preserving web_search: review it.")
    console.print("[bold green]✔ Unity Gateway connected")
    console.print("[dim]•[/dim] Using your settings")
    console.print(Panel("done", title="Configuration Complete"))
    console.print("An unfiltered diagnostic line")
    out, err = capsys.readouterr()
    assert out == ""
    assert err.count("Preserving web_search") == 1  # warnings pass through, deduplicated
    assert "An unfiltered diagnostic line" in err
    assert "connected" not in err and "Using your settings" not in err


def test_legacy_image_uses_compatibility_probe_and_adapter(fake, monkeypatch, capsys):
    interactive(monkeypatch, False)
    fake.legacy_image = True
    fake.probe = dict(MODERN_PAYLOAD, configured=True)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    command = fake.child_commands[0]
    assert "python3 -c" in command
    assert "UCODE_QUIET_STARTUP" not in command
    assert "predates ug cloud-probe" in result.output


def test_legacy_image_saved_for_another_workspace_is_not_overwritten(fake, monkeypatch):
    interactive(monkeypatch, False)
    fake.legacy_image = True
    fake.probe = dict(
        MODERN_PAYLOAD, configured=False, workspace="https://other.cloud.databricks.com"
    )
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1
    assert "will not overwrite" in result.output
    assert fake.configure_commands == []


@pytest.mark.parametrize(
    ("state", "workspace", "profile"),
    [
        (
            {"workspace": "https://other.cloud.databricks.com", "profile": "DEFAULT"},
            "https://other.cloud.databricks.com",
            "DEFAULT",
        ),
        ({"workspace": None, "profile": None}, None, None),
    ],
)
@_POSIX_ONLY
def test_legacy_probe_reports_saved_workspace_and_tolerates_null(
    monkeypatch, tmp_path, capsys, state, workspace, profile
):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".databrickscfg").write_text(
        "[DEFAULT]\nhost = https://test.cloud.databricks.com\ntoken = dapi-secret-value-0123456789\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("ucode.state.load_state", lambda: state)
    argv = cloud_compat.legacy_probe_argv("https://test.cloud.databricks.com")
    monkeypatch.setattr(sys, "argv", ["-c", *argv[3:]])
    exec(compile(argv[2], "<legacy-probe>", "exec"), {})
    payload = json.loads(capsys.readouterr().out)
    # The version lets the launcher name the image's ug; it is the installed distribution's.
    assert payload.pop("version") == metadata.version("unity-gateway")
    assert payload == {
        "credential_available": True,
        "configured": False,
        "workspace": workspace,
        "profile": profile,
    }


@_POSIX_ONLY
def test_legacy_probe_matches_a_scheme_less_host_like_the_modern_probe(
    monkeypatch, tmp_path, capsys
):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".databrickscfg").write_text(
        "[DEFAULT]\nhost = test.cloud.databricks.com/\ntoken = dapi-secret-value-0123456789\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        "ucode.state.load_state",
        lambda: {"workspace": "test.cloud.databricks.com", "profile": "DEFAULT", "use_pat": True},
    )
    argv = cloud_compat.legacy_probe_argv("https://test.cloud.databricks.com")
    monkeypatch.setattr(sys, "argv", ["-c", *argv[3:]])
    exec(compile(argv[2], "<legacy-probe>", "exec"), {})
    payload = json.loads(capsys.readouterr().out)
    assert payload["credential_available"] is True
    assert payload["configured"] is True


def test_legacy_probe_without_ucode_on_python3_points_at_a_local_ug(fake, monkeypatch):
    """A legacy image's python3 that cannot import ucode gets an actionable message, not a traceback."""
    target = fake.target()
    endpoint = cloud.ssh_endpoint(target, "test-sbx")
    real_run = fake.run

    def run(args, **kwargs):
        if args[0] == SSH and "python3 -c" in args[-1]:
            return _ok(returncode=1, stderr="ModuleNotFoundError: No module named 'ucode'\n")
        if args[0] == SSH and "cloud-probe" in args[-1]:
            return _ok(returncode=2, stderr="Error: No such command 'cloud-probe'.\n")
        return real_run(args, **kwargs)

    monkeypatch.setattr(cloud, "run", run)
    with pytest.raises(RuntimeError, match="--ug-version local") as error:
        cloud.remote_status(target, endpoint)
    assert "Traceback" not in str(error.value)


def test_unreadable_probe_output_is_reported_as_version_skew(fake, monkeypatch):
    target = fake.target()
    endpoint = cloud.ssh_endpoint(target, "test-sbx")
    monkeypatch.setattr(cloud, "remote_run", lambda t, e, c: _ok("not json"))
    with pytest.raises(RuntimeError, match="Upgrade ug in the Sandbox image"):
        cloud.remote_status(target, endpoint)


def test_newer_protocol_warns_without_blocking(fake, monkeypatch, capsys):
    interactive(monkeypatch)
    fake.probe = dict(MODERN_PAYLOAD, protocol=cloud_probe.PROBE_PROTOCOL + 1)
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 0, result.output
    assert "newer cloud protocol" in result.output


@_POSIX_ONLY
def test_cloud_probe_reports_readiness_without_credentials(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".databrickscfg").write_text(
        "[DEFAULT]\nhost = https://test.cloud.databricks.com\ntoken = dapi-secret-value-0123456789\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        cloud_probe,
        "load_state",
        lambda: {
            "workspace": "https://test.cloud.databricks.com",
            "profile": "DEFAULT",
            "use_pat": True,
        },
    )
    payload = cloud_probe.status("https://test.cloud.databricks.com")
    assert payload["configured"] is True
    assert payload["credential_available"] is True
    assert payload["protocol"] == cloud_probe.PROBE_PROTOCOL
    assert "dapi-secret-value" not in json.dumps(payload)


@_POSIX_ONLY
def test_cloud_probe_matches_a_scheme_less_profile_host(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".databrickscfg").write_text(
        "[DEFAULT]\nhost = test.cloud.databricks.com\ntoken = dapi-secret-value-0123456789\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        cloud_probe,
        "load_state",
        lambda: {
            "workspace": "https://test.cloud.databricks.com/",
            "profile": "DEFAULT",
            "use_pat": True,
        },
    )
    payload = cloud_probe.status("https://test.cloud.databricks.com")
    assert payload["credential_available"] is True
    assert payload["configured"] is True


def test_legacy_detection_only_matches_unknown_cloud_probe(fake):
    assert cloud_compat.is_legacy_image("Error: No such command 'cloud-probe'.")
    assert not cloud_compat.is_legacy_image("Error: No such command 'other'.")


def test_quiet_startup_hides_status_but_keeps_warnings(monkeypatch, capsys):
    monkeypatch.setenv(ui.QUIET_STARTUP_ENV, "1")
    ui.print_success("Unity Gateway connected")
    ui.print_note("Using your settings")
    ui.print_important("No managed coding agent config found; using your own settings")
    ui.print_section("Launching Claude")
    ui.print_warning("Review your MCP configuration.")
    ui.print_err("Authentication failed")
    output = capsys.readouterr()
    assert "connected" not in output.out and "Using your settings" not in output.out
    assert "Launching" not in output.out
    assert "No managed coding agent config found" in output.out
    assert "Review your MCP configuration." in output.out
    assert "Authentication failed" in output.err


def test_ssh_timeout_reports_briefly_without_the_proxy_command(fake, monkeypatch):
    """N6: a raw TimeoutExpired carries the whole ssh argv, ProxyCommand included."""
    interactive(monkeypatch, False)
    real_run = fake.run

    def timed_out_ssh(args, **kwargs):
        if args[0] == SSH:
            raise subprocess.TimeoutExpired(args, 300)
        return real_run(args, **kwargs)

    monkeypatch.setattr(cloud, "run", timed_out_ssh)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1
    assert "Sandbox command timed out after 300 seconds." in result.output
    assert "ProxyCommand" not in result.output
    assert fake.deleted == ["test-sbx"]


def test_cli_error_prefix_is_printed_once(fake, monkeypatch):
    """U1: the Databricks CLI's messages already start with `Error:`; do not double it."""
    interactive(monkeypatch, False)
    real_run = fake.run

    def failing_ssh(args, **kwargs):
        if args[0] == SSH:
            return _ok(returncode=1, stderr="Error: A new access token could not be issued.\n")
        return real_run(args, **kwargs)

    monkeypatch.setattr(cloud, "run", failing_ssh)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1
    assert "Error: A new access token could not be issued." in result.output
    assert "Error: Error" not in result.output


def test_quiet_startup_keeps_the_budget_recommendation(monkeypatch, capsys):
    from ucode import cli

    monkeypatch.setenv(ui.QUIET_STARTUP_ENV, "1")
    recommendation = {
        "current_spend": 450.0,
        "effective_threshold": 500.0,
        "agent": "claude",
        "model": "databricks-claude-sonnet",
    }
    cli._print_budget_panel(recommendation, "claude")
    out = capsys.readouterr().out
    assert "90%" in out and "databricks-claude-sonnet" in out
    assert "Launching" not in out


def test_quiet_startup_is_not_inherited_by_the_agent(tmp_path):
    """The agent's shell, and any ug run in it, must not inherit quiet startup."""
    script = (
        "import os, sys\n"
        "from ucode import ui\n"
        "assert ui.is_quiet_startup()\n"
        "assert ui.QUIET_STARTUP_ENV not in os.environ\n"
        "sys.exit(0)\n"
    )
    env = {**os.environ, ui.QUIET_STARTUP_ENV: "1"}
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr


def test_headless_remote_output_wraps_to_the_local_terminal_width(fake, monkeypatch):
    interactive(monkeypatch, False)
    monkeypatch.setattr(cloud, "_stderr_columns", lambda: 132)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert "UCODE_COLUMNS=132" in fake.child_commands[0]


def test_interactive_session_keeps_its_own_terminal_size(fake, monkeypatch):
    interactive(monkeypatch)
    monkeypatch.setattr(cloud, "_stderr_columns", lambda: 132)
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 0, result.output
    assert "UCODE_COLUMNS" not in fake.session_argv[-1]


def test_stderr_width_is_read_only_from_a_terminal(monkeypatch):
    monkeypatch.setattr(cloud, "_stderr_attached", lambda: False)
    assert cloud._stderr_columns() is None
    monkeypatch.setattr(cloud, "_stderr_attached", lambda: True)
    monkeypatch.setattr(cloud.os, "get_terminal_size", lambda _fd: os.terminal_size((132, 40)))
    assert cloud._stderr_columns() == 132


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("132", "132"), ("5", "default"), ("wide", "default"), ("99999", "default")],
)
def test_columns_request_is_applied_once_and_never_reaches_the_agent(raw, expected):
    """The width a launcher passes applies to both consoles and is removed before any agent runs."""
    script = (
        "import os\n"
        "from rich.console import Console\n"
        "from ucode import ui\n"
        f"expected = {expected!r}\n"
        "default = Console(highlight=False).width\n"
        "want = int(expected) if expected != 'default' else default\n"
        "assert ui.console.width == ui.err_console.width == want, (ui.console.width, want)\n"
        "assert ui.COLUMNS_ENV not in os.environ\n"
    )
    env = {**os.environ, ui.COLUMNS_ENV: raw}
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr


def test_phase_timings_print_once_when_requested(fake, monkeypatch):
    interactive(monkeypatch, False)
    monkeypatch.setenv(cloud.TIMING_ENV, "1")
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    timings = [line for line in result.output.splitlines() if line.startswith("Timings: ")]
    assert len(timings) == 1
    names = [name for name, _seconds in re.findall(r"([a-z-]+) (\d+\.\d)s", timings[0])]
    assert {"create", "ssh-endpoint", "probe", "auth", "policy-verify", "agent", "delete"} <= set(
        names
    )
    assert names[-1] == "total"


def test_bare_cloud_reports_one_complete_timing_summary(fake, monkeypatch):
    interactive(monkeypatch)
    _managed_default(monkeypatch, None)
    monkeypatch.setenv(cloud.TIMING_ENV, "1")
    result = invoke("--profile", "test")
    assert result.exit_code == 0, result.output
    timings = [line for line in result.output.splitlines() if line.startswith("Timings: ")]
    assert len(timings) == 1
    names = [name for name, _seconds in re.findall(r"([a-z-]+) (\d+\.\d)s", timings[0])]
    assert {"resolve", "create", "agent"} <= set(names)
    assert names[-1] == "total"


def test_phase_timings_are_silent_unless_requested(fake, monkeypatch):
    interactive(monkeypatch, False)
    monkeypatch.delenv(cloud.TIMING_ENV, raising=False)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert "Timings:" not in result.output


def test_phase_timings_still_print_when_the_launch_fails(fake, monkeypatch):
    interactive(monkeypatch)
    monkeypatch.setenv(cloud.TIMING_ENV, "1")
    fake.credentials_missing = True
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 1
    assert "Timings: " in result.output and " total " in result.output


def test_status_spinner_is_interactive_only(fake, monkeypatch):
    spinner = Mock(side_effect=lambda message: contextlib.nullcontext())
    monkeypatch.setattr(cloud.ui, "spinner", spinner)
    interactive(monkeypatch, False)
    invoke("--profile", "test", "claude", "-p", "hi")
    assert spinner.call_args_list == []
    interactive(monkeypatch)
    invoke("--profile", "test", "claude")
    messages = [call.args[0] for call in spinner.call_args_list]
    assert "Creating Sandbox..." in messages


# Claude's first-run onboarding and folder trust, pre-accepted for the launch directory only.

# Root reads a file whatever its mode, so the unreadable-file case only means something otherwise.
_PROTECTED_FILES_ENFORCED = os.name != "nt" and os.geteuid() != 0


def run_trust_snippet(home: Path, directory: Path, *, config_dir: Path | None = None):
    """Run the Sandbox snippet with this interpreter, as the Sandbox's python3 would."""
    env = {**os.environ, "HOME": str(home)}
    env.pop("CLAUDE_CONFIG_DIR", None)
    if config_dir is not None:
        env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    env["PATH"] = os.pathsep.join([os.path.dirname(sys.executable), env.get("PATH", "")])
    return subprocess.run(
        [sys.executable, "-c", cloud.CLAUDE_TRUST_SNIPPET, str(directory)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


TRUSTED_PROJECT = {"hasTrustDialogAccepted": True}


@_POSIX_ONLY
def test_trust_snippet_creates_the_config_when_missing(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "my project"
    project.mkdir()
    result = run_trust_snippet(home, project)
    assert result.returncode == 0, result.stderr
    assert json.loads((home / ".claude.json").read_text()) == {
        "hasCompletedOnboarding": True,
        "projects": {os.path.realpath(project): TRUSTED_PROJECT},
    }


@_POSIX_ONLY
def test_trust_snippet_keeps_every_other_setting_and_project(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "my project"
    project.mkdir()
    existing = {
        "theme": "dark",
        "numStartups": 4,
        "projects": {
            "/elsewhere": {"allowedTools": ["Bash"]},
            os.path.realpath(project): {"allowedTools": ["Read"]},
        },
    }
    (home / ".claude.json").write_text(json.dumps(existing))
    result = run_trust_snippet(home, project)
    assert result.returncode == 0, result.stderr
    config = json.loads((home / ".claude.json").read_text())
    assert config["theme"] == "dark" and config["numStartups"] == 4
    assert config["hasCompletedOnboarding"] is True
    assert config["projects"]["/elsewhere"] == {"allowedTools": ["Bash"]}
    assert config["projects"][os.path.realpath(project)] == {
        "allowedTools": ["Read"],
        "hasTrustDialogAccepted": True,
    }


@_POSIX_ONLY
def test_trust_snippet_honours_claude_config_dir_and_writes_privately(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    config_dir = tmp_path / "claude config"
    config_dir.mkdir()
    (config_dir / ".claude.json").write_text("{}")
    (config_dir / ".claude.json").chmod(0o644)
    project = tmp_path / "project"
    project.mkdir()
    result = run_trust_snippet(home, project, config_dir=config_dir)
    assert result.returncode == 0, result.stderr
    assert not (home / ".claude.json").exists()
    config = json.loads((config_dir / ".claude.json").read_text())
    assert config["hasCompletedOnboarding"] is True
    if os.name != "nt":
        assert stat.S_IMODE((config_dir / ".claude.json").stat().st_mode) == 0o600
    assert sorted(path.name for path in config_dir.iterdir()) == [".claude.json"]


@_POSIX_ONLY
@pytest.mark.parametrize("contents", ["[1, 2]", '"just a string"', "not json", '{"projects": []}'])
def test_trust_snippet_leaves_a_config_it_cannot_safely_extend_untouched(tmp_path, contents):
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (home / ".claude.json").write_text(contents)
    result = run_trust_snippet(home, project)
    assert result.returncode == 0, result.stderr
    assert (home / ".claude.json").read_text() == contents
    assert sorted(path.name for path in home.iterdir()) == [".claude.json"]


@_POSIX_ONLY
@pytest.mark.skipif(not _PROTECTED_FILES_ENFORCED, reason="needs a non-root POSIX user")
def test_trust_snippet_leaves_an_unreadable_config_untouched(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    config = home / ".claude.json"
    config.write_text("{}")
    config.chmod(0)
    try:
        result = run_trust_snippet(home, project)
        assert result.returncode == 0, result.stderr
        assert stat.S_IMODE(config.stat().st_mode) == 0
    finally:
        config.chmod(0o600)
    assert json.loads(config.read_text()) == {}


@_POSIX_ONLY
def test_trust_prelude_runs_in_the_sandbox_shell_before_the_launch(tmp_path):
    """Scenario: the single remote command trusts the directory, then the launch runs in it."""
    recorded = tmp_path / "launched.json"
    fake_ug = tmp_path / "ug"
    fake_ug.write_text(
        f"#!{sys.executable} -I\n"
        "import json, sys\n"
        f"open({str(recorded)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
    )
    fake_ug.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text('{"theme": "dark"}')
    project = tmp_path / "my project"
    t = cloud.Target(WORKSPACE, None, None, str(project))
    command = cloud.remote_command(
        t,
        cloud.modern_launch_argv("claude", ["-p", "hi"], t.host, str(fake_ug)),
        prelude=cloud.claude_trust_prelude(str(project)),
    )
    argv = fake_endpoint(command)
    joined = " ".join(argv[argv.index("sandbox-agent@sandbox-x") + 1 :])
    env = {**os.environ, "HOME": str(home)}
    env.pop("CLAUDE_CONFIG_DIR", None)
    env["PATH"] = os.pathsep.join([os.path.dirname(sys.executable), env.get("PATH", "")])
    result = subprocess.run(
        ["sh", "-c", joined], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(recorded.read_text()) == ["claude", "--workspace", t.host, "-p", "hi"]
    config = json.loads((home / ".claude.json").read_text())
    assert config["theme"] == "dark" and config["hasCompletedOnboarding"] is True
    assert config["projects"][os.path.realpath(project)] == TRUSTED_PROJECT


def test_interactive_claude_runs_the_trust_prelude_before_the_launch(fake, monkeypatch):
    interactive(monkeypatch)
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 0, result.output
    script = shlex.split(fake.session_argv[-1])[2]
    assert "python3 -c" in script
    assert script.index("python3 -c") < script.index("exec ")
    assert shlex.quote("/home/sandbox-agent/project") in script


def test_interactive_codex_skips_the_trust_prelude(fake, monkeypatch):
    interactive(monkeypatch)
    result = invoke("--profile", "test", "codex")
    assert result.exit_code == 0, result.output
    assert "python3 -c" not in shlex.split(fake.session_argv[-1])[2]


def test_headless_claude_skips_the_trust_prelude(fake, monkeypatch):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert "python3 -c" not in fake.child_commands[0]


def test_headless_claude_asks_the_sandbox_ug_for_auto_permission_mode(fake, monkeypatch):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert "UCODE_CLOUD_HEADLESS_AUTO=1" in fake.child_commands[0]


def test_interactive_claude_does_not_ask_for_auto_permission_mode(fake, monkeypatch):
    interactive(monkeypatch)
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 0, result.output
    assert "UCODE_CLOUD_HEADLESS_AUTO" not in fake.session_argv[-1]


def test_headless_codex_does_not_ask_for_auto_permission_mode(fake, monkeypatch):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", "codex", "exec", "hi")
    assert result.exit_code == 0, result.output
    assert "UCODE_CLOUD_HEADLESS_AUTO" not in fake.child_commands[0]


# Sandbox creation, CLI support and error surfaces.


def test_quota_rejection_stops_retries_and_hides_debug_secrets(monkeypatch):
    import time

    processes = []

    def start(args, **kwargs):
        assert "--debug" in args
        code = (
            "import sys,time; "
            "print('Authorization: secret-test-value', file=sys.stderr, flush=True); "
            "print('RESOURCE_EXHAUSTED: Cannot create sandboxes because it would exceed "
            "the configured limit of 200.', file=sys.stderr, flush=True); time.sleep(60)"
        )
        process = subprocess.Popen([sys.executable, "-c", code], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(cloud, "popen", start)
    monkeypatch.setattr(cloud, "databricks_cli_path", lambda: "databricks")
    t = cloud.Target("https://test.cloud.databricks.com", None, None, "/tmp/project")
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="configured limit: 200") as error:
        cloud.create_sandbox(t, "ug-cloud-claude-abcdef12", persistent=False)
    assert "secret-test-value" not in str(error.value)
    assert time.monotonic() - started < 10
    assert processes[0].poll() is not None


def test_create_failure_shows_redacted_cli_error_line(monkeypatch):
    code = (
        "import sys; print('DEBUG Authorization: Bearer dapi0123456789abcdef0123', file=sys.stderr);"
        "print('Error: failed to create sandbox: workspace rejected the request', file=sys.stderr);"
        "sys.exit(1)"
    )
    monkeypatch.setattr(
        cloud,
        "popen",
        lambda args, **kwargs: subprocess.Popen([sys.executable, "-c", code], **kwargs),
    )
    monkeypatch.setattr(cloud, "databricks_cli_path", lambda: "databricks")
    t = cloud.Target("https://test.cloud.databricks.com", None, None, "/tmp/project")
    with pytest.raises(RuntimeError, match="workspace rejected the request") as error:
        cloud.create_sandbox(t, "ug-cloud-claude-abcdef12", persistent=False)
    assert "dapi0123456789abcdef0123" not in str(error.value)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("client_secret=abc123", "client_secret=<redacted>"),
        ('"access_token": "abc123"', '"access_token": "<redacted>"'),
        ("refresh_token=xyz456", "refresh_token=<redacted>"),
        ('{"token": "t0k3nvalue"}', '{"token": "<redacted>"}'),
        ("DATABRICKS_TOKEN=dapi0123456789abc", "DATABRICKS_TOKEN=<redacted>"),
        ("Cookie: session=s3ss10nvalue", "Cookie: session=<redacted>"),
        ("password=hunter2", "password=<redacted>"),
        # Plain lines, including plural keys and token counts, stay intact.
        ("Sandbox: test-sbx", "Sandbox: test-sbx"),
        ("hostname sandbox-5f2c1a9e", "hostname sandbox-5f2c1a9e"),
        ("tokens used: 1234", "tokens used: 1234"),
        ("session-count 3", "session-count 3"),
        ("user sandbox-agent", "user sandbox-agent"),
    ],
)
def test_redact_covers_secret_key_shapes_and_keeps_plain_lines(line, expected):
    assert cloud.redact(line) == expected


def test_create_success_returns_json(monkeypatch):
    monkeypatch.setattr(cloud, "databricks_cli_path", lambda: "databricks")
    monkeypatch.setattr(
        cloud,
        "popen",
        lambda args, **kwargs: subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import json; print(json.dumps(dict(name='sandboxes/created')))",
            ],
            **kwargs,
        ),
    )
    t = cloud.Target("https://test.cloud.databricks.com", None, None, "/tmp/project")
    assert json.loads(cloud.create_sandbox(t, "ug-cloud-claude-abcdef12", persistent=False)) == {
        "name": "sandboxes/created"
    }


@pytest.mark.parametrize(
    ("version", "ok"),
    [
        ("Databricks CLI v1.28.0", False),
        ("Databricks CLI v1.29.0", True),
        ("Databricks CLI v1.31.0", True),
    ],
)
def test_cli_version_gate_names_the_minimum(monkeypatch, version, ok):
    monkeypatch.setattr(cloud, "databricks_cli_path", lambda: "databricks")
    monkeypatch.setattr(cloud, "_checked_clis", set())
    monkeypatch.setattr(cloud, "run", Mock(return_value=_ok(version + "\n")))
    if ok:
        cloud.ensure_cli()
    else:
        with pytest.raises(RuntimeError, match="Upgrade it to 1.29.0"):
            cloud.ensure_cli()


@pytest.mark.parametrize(
    ("os_name", "command"),
    [(OS.MACOS, "brew upgrade databricks"), (OS.LINUX, "setup-cli/main/install.sh")],
)
def test_old_cli_error_gives_the_upgrade_command_and_binary_path(monkeypatch, os_name, command):
    monkeypatch.setattr(cloud, "current_os", lambda: os_name)
    monkeypatch.setattr(cloud, "databricks_cli_path", lambda: "/opt/old/databricks")
    monkeypatch.setattr(cloud, "_checked_clis", set())
    monkeypatch.setattr(cloud, "run", Mock(return_value=_ok("Databricks CLI v1.20.0\n")))
    with pytest.raises(RuntimeError) as raised:
        cloud.ensure_cli()
    message = str(raised.value)
    assert "/opt/old/databricks" in message
    assert command in message
    assert "which -a databricks" in message


def test_windows_is_rejected_with_a_clear_message(monkeypatch):
    monkeypatch.setattr(cloud, "current_os", lambda: OS.WINDOWS)
    monkeypatch.setattr(cloud, "load_state", lambda: {})
    monkeypatch.setattr(cloud.shutil, "which", lambda _: SSH)
    with pytest.raises(RuntimeError, match="not supported on Windows"):
        cloud.target("https://test.cloud.databricks.com", None, None, "/tmp/project")


def test_invalid_sandbox_id_is_rejected_before_any_call(fake):
    with pytest.raises(RuntimeError, match="Invalid Sandbox ID"):
        cloud.target("https://test.cloud.databricks.com", "test", "bad id", "/tmp/project")


def test_profile_without_a_host_is_a_clear_error_not_a_crash(fake, monkeypatch):
    monkeypatch.setattr(cloud, "list_profile_entries", lambda: [{"name": "nohost"}])
    result = invoke("--profile", "nohost", "claude")
    assert result.exit_code == 1
    assert "has no host" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_list_stays_on_the_profile(monkeypatch, fake):
    handoff = Mock()
    monkeypatch.setattr(cloud, "exec_or_spawn", handoff)
    assert invoke("--profile", "test", "list").exit_code == 0
    assert handoff.call_args.args[0][:3] == ["databricks", "sandbox", "list"]
    assert "-p" in handoff.call_args.args[0]


def test_sandbox_row_name_must_have_the_sandboxes_prefix():
    assert cloud.sandbox_id({"name": "sandboxes/abc-123"}) == "abc-123"
    assert cloud.sandbox_id({"name": "abc"}) is None
    assert cloud.sandbox_id({"name": "sandboxes/bad id"}) is None
    assert cloud.sandbox_id(None) is None


# Coding agent configuration: a Sandbox must apply the workspace config this machine applies.


def _sandbox_reports(fake, *, cac=None, cac_error=None, protocol=2):
    fake.probe = dict(MODERN_PAYLOAD, protocol=protocol, cac=cac, cac_error=cac_error)


def test_matching_configs_launch_and_print_the_receipt(fake, monkeypatch):
    """Scenario: this machine and the Sandbox apply the same workspace config; `ug cloud claude -p`.
    Expected: the agent runs in the Sandbox and the output names the matched revision."""
    raw = coding_agent_config()
    fake.local_listing = [raw]
    _sandbox_reports(fake, cac=receipt_for(raw))
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.child_commands
    assert "Sandbox applied coding agent config" in plain(result.output)
    assert "matches local" in plain(result.stderr)
    assert "matches local" not in result.stdout
    assert receipt_for(raw)["sha"] in result.output


def test_configs_match_by_revision_even_when_the_hashes_differ(fake):
    """Scenario: the Sandbox's ug normalizes the config differently, so its receipt's hash differs
    from this machine's. Expected: the server-assigned revision is what matches, so the launch
    proceeds."""
    raw = coding_agent_config()
    fake.local_listing = [raw]
    _sandbox_reports(fake, cac=remote_receipt(update_time=raw["update_time"], sha="ffffffffffff"))
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.child_commands
    assert "matches local" in plain(result.stderr)


def test_configs_differ_when_the_revision_differs_even_if_the_hash_matches(fake):
    """Scenario: two configs whose receipts happen to carry the same content hash but different
    revisions. Expected: the differing revision refuses the launch."""
    raw = coding_agent_config()
    fake.local_listing = [raw]
    _sandbox_reports(
        fake, cac=remote_receipt(update_time="2026-11-01T00:00:00Z", sha=receipt_for(raw)["sha"])
    )
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert fake.child_commands == []
    assert "Launch refused before the agent started" in plain(result.output)


def test_receipts_fall_back_to_the_hash_when_the_revision_is_missing(fake):
    """Scenario: one side's receipt predates the `update_time` field.
    Expected: the content hash decides, matching or refusing by itself."""
    raw = coding_agent_config()
    fake.local_listing = [raw]
    _sandbox_reports(fake, cac=remote_receipt(update_time=None, sha=receipt_for(raw)["sha"]))
    assert invoke("--profile", "test", "claude", "-p", "hi").exit_code == 0
    launched = len(fake.child_commands)  # The FakeCloud records across both invocations.
    _sandbox_reports(fake, cac=remote_receipt(update_time=None, sha="0123456789ab"))
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert len(fake.child_commands) == launched


def test_mismatched_configs_refuse_before_the_agent_and_delete_the_owned_sandbox(fake):
    """Scenario: the Sandbox applies a config that differs from this machine's.
    Expected: the agent never starts, both revisions are shown, and the Sandbox this run created is
    deleted."""
    local = coding_agent_config()
    fake.local_listing = [local]
    _sandbox_reports(fake, cac=remote_receipt())
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert fake.child_commands == []
    assert fake.deleted == ["test-sbx"]
    output = plain(result.output)
    assert "Launch refused before the agent started" in output
    assert receipt_for(local)["sha"] in result.output
    assert "0123456789ab" in result.output
    assert "Per-identity overrides" in output


def test_mismatch_on_a_reused_sandbox_refuses_and_keeps_it(fake):
    """Scenario: the same mismatch against a Sandbox selected with --id.
    Expected: refused before the agent; the Sandbox is retained with its commands, not deleted."""
    fake.local_listing = [coding_agent_config()]
    _sandbox_reports(fake, cac=remote_receipt())
    result = invoke("--profile", "test", "--id", "existing", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert fake.child_commands == []
    assert fake.deleted == []
    assert "Sandbox retained: existing" in result.output


def test_sandbox_applying_no_config_is_refused_when_this_machine_applies_one(fake):
    """Scenario: the workspace config reaches this machine but the Sandbox's ug applies none.
    Expected: refused before the agent; the reason says the Sandbox applies none."""
    fake.local_listing = [coding_agent_config()]
    _sandbox_reports(fake, cac=None)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert fake.child_commands == []
    assert "the Sandbox applies none" in plain(result.output)


def test_unreadable_sandbox_config_is_refused_when_this_machine_applies_one(fake):
    """Scenario: the Sandbox's ug cannot read the workspace config, but this machine can.
    Expected: refused before the agent, with the Sandbox's read error shown."""
    fake.local_listing = [coding_agent_config()]
    _sandbox_reports(fake, cac=None, cac_error="HTTP 503 Service Unavailable")
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert fake.child_commands == []
    assert "HTTP 503 Service Unavailable" in result.output


def test_unreadable_sandbox_config_warns_when_this_machine_applies_none(fake):
    """Scenario: neither side has a config for this identity, but the Sandbox's read failed.
    Expected: the launch proceeds with a warning that the Sandbox was not verified."""
    fake.local_listing = []
    _sandbox_reports(fake, cac=None, cac_error="HTTP 503 Service Unavailable")
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.child_commands
    assert "could not read its coding agent config" in plain(result.output)


def test_sandbox_config_is_reported_when_this_machine_applies_none(fake):
    """Scenario: the Sandbox applies a workspace config and this machine applies none.
    Expected: the launch proceeds with a warning naming the Sandbox's revision."""
    raw = coding_agent_config()
    fake.local_listing = []
    _sandbox_reports(fake, cac=receipt_for(raw))
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.child_commands
    assert "this machine applies none" in plain(result.output)


def test_no_config_on_either_side_launches_without_a_receipt(fake):
    """Scenario: neither this machine nor the Sandbox has a managed config.
    Expected: the launch proceeds and no receipt line is printed."""
    fake.local_listing = []
    _sandbox_reports(fake, cac=None)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.child_commands
    assert "coding agent config" not in plain(result.output)


def test_protocol_one_sandbox_is_refused_when_this_machine_applies_a_config(fake):
    """Scenario: an image whose ug predates the receipt, with a workspace config on this machine.
    Expected: refused before the agent, since the Sandbox cannot show it applies the same config."""
    fake.local_listing = [coding_agent_config()]
    fake.probe = dict(MODERN_PAYLOAD)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert fake.child_commands == []
    assert "cannot report its config" in plain(result.output)


def test_protocol_one_sandbox_still_launches_without_a_local_config(fake):
    """Scenario: an older image and no workspace config on this machine.
    Expected: the launch proceeds unchanged on the modern startup path."""
    fake.local_listing = []
    fake.probe = dict(MODERN_PAYLOAD)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.child_commands
    assert "/usr/local/bin/ug" in fake.child_commands[0]


def test_config_applied_during_sandbox_setup_is_the_one_verified(fake):
    """Scenario: the Sandbox is unconfigured, so its setup writes its config before the check.
    Expected: the receipt compared is the one the configured Sandbox reports, and it matches."""
    raw = coding_agent_config()
    fake.local_listing = [raw]
    fake.probe = dict(MODERN_PAYLOAD, protocol=2, configured=False, workspace=None, cac=None)
    fake.probe_after_configure = dict(
        MODERN_PAYLOAD, protocol=2, configured=True, cac=receipt_for(raw)
    )
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.configure_commands
    assert "matches local" in plain(result.output)


def test_local_policy_newer_than_this_build_stops_before_any_sandbox(fake):
    """Scenario: the workspace publishes a config this ug cannot read.
    Expected: refused with the spec error, and no Sandbox is created."""
    raw = {**coding_agent_config(), "spec_version": managed_config_mod.MAX_SPEC_VERSION + 1}
    fake.local_listing = [raw]
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert fake.created_names == []
    assert "spec_version" in result.output


def test_agent_the_config_does_not_enable_is_refused_before_any_sandbox(fake):
    """Scenario: the workspace enables only Codex and the user runs `ug cloud claude`.
    Expected: refused before a Sandbox is created, with the same guidance as a local launch."""
    fake.local_listing = [coding_agent_config(agents=("CODING_AGENT_CODEX",))]
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert fake.created_names == []
    assert "doesn't enable Claude" in plain(result.output)


def _install_policy(workspace: str, raw: dict | None = None) -> None:
    """Install this machine's policy for ``workspace``, as `ug configure` does for the machine."""
    path = managed_config_mod.MANAGED_CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"workspace": workspace, "config": raw or coding_agent_config()}),
        encoding="utf-8",
    )


def test_workspace_guard_refuses_another_installed_workspace_before_any_sandbox(fake):
    """Scenario: this machine's policy is installed for another workspace, and the launch targets
    this one. Expected: refused before a Sandbox is created, naming the installed workspace."""
    installed = "https://installed.cloud.databricks.com"
    _install_policy(installed)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert fake.created_names == []
    assert f"This machine is managed for {installed}" in plain(result.output)


def test_explicit_workspace_conflicting_with_installed_policy_is_refused(fake):
    """Scenario: `--workspace` names a workspace other than the one this machine is managed for.
    Expected: refused before a Sandbox is created, as `ug claude --workspace` is refused."""
    _install_policy(WORKSPACE)
    result = invoke("--workspace", "https://other.cloud.databricks.com", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert fake.created_names == []
    assert f"This machine is managed for {WORKSPACE}" in plain(result.output)


def test_saved_workspace_that_differs_from_the_installed_policy_follows_the_installed_one(fake):
    """Scenario: the saved selection names a workspace other than the installed policy's, and the
    launch names none. Expected: the launch targets the installed workspace, with the note
    `ug claude` prints, and no Sandbox is created for the stale one."""
    raw = coding_agent_config()
    fake.state = {"workspace": "https://saved.cloud.databricks.com"}
    _install_policy(WORKSPACE, raw)
    fake.local_listing = [raw]
    _sandbox_reports(fake, cac=receipt_for(raw))
    result = invoke("claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert f"{WORKSPACE}" in fake.probe_commands[0]
    assert "saved.cloud.databricks.com" not in fake.probe_commands[0]
    assert (
        f"This machine is managed for {WORKSPACE}; switching your workspace from "
        "https://saved.cloud.databricks.com" in plain(result.output)
    )


def test_installed_workspace_is_used_when_nothing_is_saved(fake):
    """Scenario: this machine has a policy installed and no saved workspace, and the launch names
    none. Expected: the installed workspace is used, as a first `ug claude` launch uses it."""
    raw = coding_agent_config()
    fake.state = {}
    _install_policy(WORKSPACE, raw)
    fake.local_listing = [raw]
    _sandbox_reports(fake, cac=receipt_for(raw))
    result = invoke("claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert WORKSPACE in fake.probe_commands[0]
    assert "switching your workspace" not in plain(result.output)


def test_force_agent_config_reaches_the_sandbox_probe_and_launch(fake, monkeypatch):
    """Scenario: the user opts in to opt-in configs locally with UG_FORCE_AGENT_CONFIG.
    Expected: the Sandbox's probe and launch both see the same setting."""
    monkeypatch.setenv(UG_FORCE_AGENT_CONFIG_ENV_VAR, "1")
    fake.local_listing = []
    _sandbox_reports(fake, cac=None)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert f"{UG_FORCE_AGENT_CONFIG_ENV_VAR}=1" in fake.probe_commands[0]
    assert f"{UG_FORCE_AGENT_CONFIG_ENV_VAR}=1" in fake.child_commands[0]


def test_force_agent_config_is_not_sent_when_unset(fake, monkeypatch):
    monkeypatch.delenv(UG_FORCE_AGENT_CONFIG_ENV_VAR, raising=False)
    fake.local_listing = []
    _sandbox_reports(fake, cac=None)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert UG_FORCE_AGENT_CONFIG_ENV_VAR not in fake.child_commands[0]


def test_important_notes_stay_visible_under_quiet_startup(monkeypatch, capsys):
    """Scenario: a Sandbox's ug runs with quiet startup.
    Expected: notes marked important (fail-open notices) still print,
    on stderr when asked, while ordinary notes stay hidden."""
    monkeypatch.setenv(ui.QUIET_STARTUP_ENV, "1")
    ui.print_note("ordinary note")
    ui.print_important("No managed coding agent config found; using your own settings")
    ui.print_important("Coding agent config: https://ws rev x (abc)", stderr=True)
    output = capsys.readouterr()
    assert "ordinary note" not in output.out
    assert "No managed coding agent config found" in output.out
    assert "Coding agent config: https://ws rev x (abc)" in output.err
    assert "Coding agent config" not in output.out


def _probe_home(monkeypatch, tmp_path, *, token: bool = True) -> None:
    home = tmp_path / "probe-home"
    home.mkdir(exist_ok=True)
    body = "token = dapi-secret-value-0123456789\nauth_type = pat\n" if token else ""
    (home / ".databrickscfg").write_text(f"[DEFAULT]\nhost = {WORKSPACE}\n{body}")
    monkeypatch.setenv("HOME", str(home))
    # The Sandbox's profile is a PAT profile; the CLI's profile listing is the external boundary.
    monkeypatch.setattr(
        "ucode.databricks.list_profile_entries",
        lambda **_: [{"name": "DEFAULT", "host": WORKSPACE, "auth_type": "pat"}],
    )
    monkeypatch.setattr(
        cloud_probe,
        "load_state",
        lambda: {"workspace": WORKSPACE, "profile": "DEFAULT", "use_pat": True},
    )


@_POSIX_ONLY
def test_probe_reports_the_applied_config_and_keeps_stdout_a_single_json_object(
    fake, monkeypatch, tmp_path, capsys
):
    """Scenario: the Sandbox's ug reads a saved config while the live read fails and warns.
    Expected: the probe reports the saved config's receipt, and its prints go to stderr."""
    _probe_home(monkeypatch, tmp_path)
    raw = coding_agent_config()
    managed_config_mod.save_managed_state(WORKSPACE, raw)
    monkeypatch.setattr(
        managed_config_mod,
        "fetch_managed_coding_agent_configs",
        lambda *_a, **_kw: ([], "HTTP 503 Service Unavailable"),
    )
    payload = json.loads(cloud_probe.probe_json(WORKSPACE))
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Could not read your managed configuration" in captured.err
    assert payload["cac"]["sha"] == receipt_for(raw)["sha"]
    assert payload["cac_error"] is None
    assert payload["protocol"] == cloud_probe.PROBE_PROTOCOL == 2


def test_probe_without_the_sandbox_credential_reads_no_token(fake, monkeypatch, tmp_path):
    """Scenario: the Sandbox has no service-mounted credential.
    Expected: the probe does not look up a token (which could start a browser login) and says why."""
    _probe_home(monkeypatch, tmp_path, token=False)
    monkeypatch.setattr(
        managed_config_mod,
        "get_databricks_token",
        lambda *_a: pytest.fail("the probe must not look up a token without a credential"),
    )
    payload = cloud_probe.status(WORKSPACE)
    assert payload["cac"] is None
    assert "authentication is missing" in payload["cac_error"]


@_POSIX_ONLY
def test_probe_reports_a_policy_newer_than_this_build_as_an_error(fake, monkeypatch, tmp_path):
    """Scenario: the workspace publishes a config newer than the Sandbox's ug supports.
    Expected: the probe reports an error rather than a receipt, so the launcher refuses."""
    _probe_home(monkeypatch, tmp_path)
    raw = {**coding_agent_config(), "spec_version": managed_config_mod.MAX_SPEC_VERSION + 1}
    fake.local_listing = [raw]
    payload = cloud_probe.status(WORKSPACE)
    assert payload["cac"] is None
    assert "newer Unity Gateway" in payload["cac_error"]


def test_remote_status_parses_only_a_receipt_with_a_sha(fake):
    good = cloud._status({"protocol": 2, "cac": remote_receipt(), "cac_error": None})
    assert good.cac is not None and good.cac_error is None
    malformed = cloud._status({"protocol": 2, "cac": {"update_time": "x"}, "cac_error": ""})
    assert malformed.cac is None and malformed.cac_error is None


@_POSIX_ONLY
def test_probe_reports_an_expired_credential_without_starting_a_login(fake, monkeypatch, tmp_path):
    """Scenario: the Sandbox's PAT is present but the workspace rejects it (HTTP 401).
    Expected: the probe reports `credential expired`, and never reaches for a browser login."""
    _probe_home(monkeypatch, tmp_path)
    monkeypatch.setattr(
        managed_config_mod,
        "fetch_managed_coding_agent_configs",
        lambda *_a, **_kw: ([], "HTTP 401 Unauthorized: credential rejected"),
    )
    monkeypatch.setattr(
        managed_config_mod,
        "get_databricks_token",
        lambda *_a: pytest.fail("the probe must not start a login"),
    )
    payload = cloud_probe.status(WORKSPACE)
    assert payload["cac"] is None
    assert payload["cac_error"] == "credential expired"


def test_expired_sandbox_credential_refuses_when_this_machine_applies_a_config(fake):
    """Scenario: the Sandbox reports an expired credential and this machine applies a config.
    Expected: refused before the agent, with the reason shown."""
    fake.local_listing = [coding_agent_config()]
    _sandbox_reports(fake, cac=None, cac_error="credential expired")
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1, result.output
    assert fake.child_commands == []
    assert "credential expired" in plain(result.output)


def test_expired_sandbox_credential_warns_when_this_machine_applies_none(fake):
    """Scenario: the Sandbox's credential expired and this machine applies no config.
    Expected: the launch proceeds with a warning that the Sandbox was not verified."""
    fake.local_listing = []
    _sandbox_reports(fake, cac=None, cac_error="credential expired")
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.child_commands
    assert "credential expired" in plain(result.output)


# ug in the Sandbox: `--ug-version` chooses which ug the Sandbox runs. The default (`auto`) uses
# the image's own ug when it can report its coding agent config, and otherwise installs this
# machine's build so the Sandbox can report and verify it.

OFFICIAL = "https://github.com/databricks/unity-gateway"
HEAD = "4375018652331f5aa902b13bd8351c683afe4420"
MANAGED_UG = "/home/sandbox-agent/.local/bin/ug"


class FakeLocalUg:
    """This machine's side of `--ug-version local` (and of `auto`'s fallback): installed metadata,
    git and `uv build`.

    Installed metadata, git and uv are external to ug, so they are faked at that boundary: the
    distribution lookup and the subprocess runner. Defaults describe a clean, pushed, editable
    checkout.
    """

    def __init__(self, monkeypatch, tmp_path):
        self.checkout = tmp_path / "checkout"
        self.checkout.mkdir()
        self.version = "0.2.1+577.g43750186"
        self.direct_url: dict | None = {
            "url": f"file://{self.checkout}",
            "dir_info": {"editable": True},
        }
        self.head = HEAD
        self.is_git = True
        self.dirty = ""
        self.remotes = {"origin": f"{OFFICIAL}.git"}
        self.pushed_to = {"origin"}
        self.tags = {"v0.2.1"}  # Tags the official repository has; None simulates no answer.
        self.build_returncode = 0
        self.wheel_name = "unity_gateway-0.2.1+577.g43750186-py3-none-any.whl"
        self.wheel_bytes = b"PK-fake-wheel-contents"
        self.built_into: list[Path] = []
        self.git_calls: list[list[str]] = []
        self.build_calls: list[list[str]] = []

        original = cloud_version.metadata.distribution
        local = self

        class Dist:
            # A property, so a test can retarget the installed version after the fixture ran.
            @property
            def version(self):
                return local.version

            @staticmethod
            def read_text(name):
                if name == "direct_url.json" and local.direct_url is not None:
                    return json.dumps(local.direct_url)
                return None

        def distribution(name):
            if name == "unity-gateway":
                return Dist()
            if name == "ucode":
                raise cloud_version.metadata.PackageNotFoundError(name)
            return original(name)

        monkeypatch.setattr(cloud_version.metadata, "distribution", distribution)
        monkeypatch.setattr(cloud_version, "_source_checkout", lambda: None)
        monkeypatch.setattr(cloud_version, "run", self.run)

    def run(self, argv, **kwargs):
        if argv[0] == "git":
            if argv[1] == "ls-remote":
                self.git_calls.append(argv[1:])
                if self.tags is None:
                    return _ok(returncode=128, stderr="fatal: could not resolve github.com")
                return _ok(f"{HEAD}\trefs/tags/{argv[3]}\n" if argv[3] in self.tags else "")
            args = argv[3:]  # git -C <path> ...
            self.git_calls.append(args)
            if not self.is_git:
                return _ok(returncode=128, stderr="fatal: not a git repository")
            if args[0] == "rev-parse":
                return _ok(f"{self.head}\n")
            if args[0] == "status":
                return _ok(self.dirty)
            if args[:2] == ["config", "--get-regexp"]:
                return _ok("".join(f"remote.{n}.url {u}\n" for n, u in self.remotes.items()))
            if args[:2] == ["branch", "-r"]:
                remote = args[-1].removesuffix("/*")
                return _ok(f"  {remote}/main\n" if remote in self.pushed_to else "")
            raise AssertionError(f"unexpected git call: {argv}")
        assert argv[:3] == ["uv", "build", "--wheel"], argv
        self.build_calls.append(argv)
        out_dir = Path(argv[argv.index("--out-dir") + 1])
        self.built_into.append(out_dir)
        if self.build_returncode:
            return _ok(returncode=self.build_returncode, stderr="error: build backend failed")
        (out_dir / self.wheel_name).write_bytes(self.wheel_bytes)
        return _ok()


@pytest.fixture
def local_ug(fake, monkeypatch, tmp_path):
    """The default `--ug-version auto` (no option, no environment), with this machine described by
    FakeLocalUg. The default FakeCloud image ug cannot report its config, so these launches take
    auto's fallback; a test that wants the image kept sets `fake.probe["protocol"] = 2`."""
    monkeypatch.delenv(cloud_version.ENV_VAR)
    return FakeLocalUg(monkeypatch, tmp_path)


def headless(*args):
    return invoke("--profile", "test", *args, "claude", "-p", "hi")


def ug_line(result):
    """The one `Sandbox ug ...` line the launcher prints."""
    lines = [line for line in result.stderr.splitlines() if line.startswith("Sandbox ug ")]
    assert len(lines) == 1, result.stderr
    return lines[0]


@pytest.mark.parametrize(
    ("raw", "kind", "ref"),
    [
        (None, "auto", None),
        ("", "auto", None),
        ("auto", "auto", None),
        ("local", "local", None),
        ("image", "image", None),
        ("0.2.1", "release", "v0.2.1"),
        ("v0.2.1", "release", "v0.2.1"),
        ("git:main", "git", "main"),
        ("git:rohit.a/cloud-agents-cac", "git", "rohit.a/cloud-agents-cac"),
        ("git:0.1.0+d227798", "git", "0.1.0+d227798"),
        (f"git:{HEAD}", "git", HEAD),
    ],
)
def test_ug_version_spec_values(raw, kind, ref):
    spec = cloud_version.parse_spec(raw)
    assert (spec.kind, spec.ref) == (kind, ref)


@pytest.mark.parametrize(
    "raw",
    [
        "git:",
        "git:main; rm -rf /",
        "git:$(id)",
        "git:`id`",
        "git:main'",
        'git:main"',
        "git:a b",
        "git:a\nb",
        "git:-rf",
        "git:--upload-pack=x",
        "git:a..b",
        "git:/abs",
        "git:main@evil",
        "git:main#frag",
        "git:ma|in",
        "git:a&b",
        "0.2",
        "0.2.1; id",
        "latest",
        "pypi:unity-gateway",
        "unity-gateway==0.0.0b0",
    ],
)
def test_unsafe_or_unknown_ug_version_is_rejected(raw, fake):
    with pytest.raises(cloud_version.VersionSpecError):
        cloud_version.parse_spec(raw)
    result = invoke("--profile", "test", "--ug-version", raw, "claude", "-p", "hi")
    assert result.exit_code == 2, result.output
    assert fake.created_names == [] and fake.remote_commands == []


def test_unsafe_ug_version_in_the_environment_is_rejected_for_a_launch_only(fake, monkeypatch):
    monkeypatch.setenv(cloud_version.ENV_VAR, "git:x;y")
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 2 and fake.created_names == []
    # A typo in the environment must not block commands that never install ug.
    assert invoke("--profile", "test", "delete", "existing", "--yes").exit_code == 0
    assert fake.exec_argv[:3] == ["databricks", "sandbox", "delete"]


def test_ug_version_option_is_documented_in_help():
    result = invoke("--help")
    assert "--ug-version" in result.output
    assert cloud_version.ENV_VAR in result.output


def test_auto_with_an_old_image_ug_falls_back_to_this_machines_build(
    fake, local_ug, headless_launch
):
    """Scenario: no option is given (the default `auto`) and the image's ug cannot report its
    config. Expected: this machine's exact commit is installed from GitHub, never a wheel and
    never PyPI, and the line names the image's ug it replaced."""
    local_ug.direct_url = {
        "url": OFFICIAL,
        "vcs_info": {"vcs": "git", "commit_id": HEAD, "requested_revision": "main"},
    }
    result = headless()
    assert result.exit_code == 0, result.output
    (script,) = fake.install_commands
    assert f"'unity-gateway @ git+{OFFICIAL}@{HEAD}'" in script
    assert "pypi" not in script.lower() and "--index" not in script
    assert local_ug.build_calls == [] and fake.uploads == {}
    assert fake.marker["source"] == "git" and fake.marker["rev"] == HEAD
    assert ug_line(result) == (
        f"Sandbox ug 0.2.1+999.g{HEAD[:8]} (installed: the image's ug 0.2.1 predates ug cloud)"
    )


def test_auto_default_uses_the_image_ug_when_it_reports_its_config(fake, local_ug, headless_launch):
    """Scenario: no option is given (the default `auto`) and the image's ug can report its
    config. Expected: nothing is installed or built locally, the line says the image's ug ran,
    and the launch uses the image's executable."""
    fake.probe = dict(MODERN_PAYLOAD, protocol=2)
    # A dirty checkout would build a wheel if the fallback plan were resolved; auto must not.
    local_ug.dirty = " M src/ucode/cloud.py\n"
    result = headless()
    assert result.exit_code == 0, result.output
    assert fake.install_commands == [] and fake.uploads == {}
    assert local_ug.build_calls == []
    assert ug_line(result) == "Sandbox ug 0.2.1 (from image)"
    assert "/usr/local/bin/ug" in fake.child_commands[0]
    assert ".local/bin" not in fake.child_commands[0]


def test_auto_fallback_when_the_local_ug_cannot_be_identified_fails_with_guidance(
    fake, local_ug, headless_launch
):
    """Scenario: the default `auto` falls back for an old image, but nothing says which ug build
    this machine runs. Expected: the existing reinstall guidance, and the Sandbox this run
    created is deleted."""
    local_ug.direct_url = None
    result = headless()
    assert result.exit_code == 1
    message = plain(result.stderr)
    assert "ug upgrade" in message and "--ug-version 0.2.1" in message
    assert "git:<ref>" in message and "--ug-version image" in message
    assert fake.child_commands == []
    assert fake.deleted == ["test-sbx"]


def test_auto_falls_back_when_the_image_has_no_ug_at_all(fake, local_ug, headless_launch):
    """Scenario: the default `auto` on an image whose PATH provides no ug. Expected: the launch
    falls back to this machine's build instead of refusing, as the old default did, and the line
    names the image's ug as unknown."""
    fake.image_ug_missing = True
    result = headless()
    assert result.exit_code == 0, result.output
    assert fake.install_commands
    assert MANAGED_UG in remote_argv(fake.child_commands[0])
    assert ug_line(result).endswith("(installed: the image has no usable ug)")


def test_auto_falls_back_when_the_legacy_images_python3_lacks_ucode(
    fake, local_ug, headless_launch, monkeypatch
):
    """Scenario: a legacy image whose python3 cannot import ucode, so its ug can report nothing.
    Expected: the default falls back to this machine's build instead of refusing."""
    fake.legacy_image = True
    real_run = fake.run

    def run(args, **kwargs):
        if args[0] == SSH and "python3 -c" in args[-1] and "cloud-probe" not in args[-1]:
            return _ok(returncode=1, stderr="ModuleNotFoundError: No module named 'ucode'\n")
        return real_run(args, **kwargs)

    monkeypatch.setattr(cloud, "run", run)
    result = headless()
    assert result.exit_code == 0, result.output
    assert fake.install_commands and MANAGED_UG in remote_argv(fake.child_commands[0])
    assert ug_line(result).endswith("(installed: the image has no usable ug)")


def test_auto_fallback_with_a_failed_local_build_deletes_the_sandbox(
    fake, local_ug, headless_launch
):
    """Scenario: the default `auto` falls back for an old image, and the local wheel build fails.
    Expected: a clear error, no install, and the Sandbox this run created is deleted."""
    local_ug.dirty = " M src/ucode/cloud.py\n"
    local_ug.build_returncode = 1
    result = headless()
    assert result.exit_code == 1
    assert "Could not build this machine's ug" in plain(result.stderr)
    assert fake.install_commands == [] and fake.child_commands == []
    assert fake.deleted == ["test-sbx"]


def test_local_still_always_installs_this_machines_build(fake, local_ug, headless_launch):
    """Scenario: `--ug-version local` on an image whose ug is new enough for `auto` to keep.
    Expected: the local build is installed anyway; local is opt-in for testing unreleased code."""
    fake.probe = dict(MODERN_PAYLOAD, protocol=2)
    result = headless("--ug-version", "local")
    assert result.exit_code == 0, result.output
    assert fake.install_commands
    assert ug_line(result).endswith("(installed to match your local ug)")


@pytest.fixture
def headless_launch(monkeypatch):
    interactive(monkeypatch, False)


def test_clean_pushed_checkout_installs_its_commit_from_github(fake, local_ug, headless_launch):
    result = headless()
    assert result.exit_code == 0, result.output
    (script,) = fake.install_commands
    assert f"'unity-gateway @ git+{OFFICIAL}@{HEAD}'" in script
    assert local_ug.build_calls == [] and fake.uploads == {}


@pytest.mark.parametrize(
    "change",
    [
        lambda local: setattr(local, "dirty", " M src/ucode/cloud.py\n"),
        lambda local: setattr(local, "dirty", "?? src/ucode/new_module.py\n"),
        lambda local: setattr(local, "pushed_to", set()),
        lambda local: setattr(local, "remotes", {"origin": "https://github.com/someone/fork.git"}),
    ],
    ids=["modified", "untracked-source", "unpushed", "origin-is-a-fork"],
)
def test_dirty_or_unpushed_checkout_installs_a_wheel_built_locally(
    fake, local_ug, headless_launch, change
):
    """Scenario: the local checkout has changes GitHub does not have.
    Expected: its wheel is built, streamed to the Sandbox under its real name, installed from
    there, and the local build directory is gone afterwards."""
    change(local_ug)
    result = headless()
    assert result.exit_code == 0, result.output
    assert fake.uploads == {local_ug.wheel_name: local_ug.wheel_bytes}
    (script,) = fake.install_commands
    assert f'"$HOME/.cache/ug-cloud"/{local_ug.wheel_name}' in script
    assert "git+" not in script
    assert fake.marker == {
        "version": "0.2.1+577.g43750186",
        "source": "wheel",
        "sha256": hashlib.sha256(local_ug.wheel_bytes).hexdigest(),
    }
    assert ug_line(result) == (
        "Sandbox ug 0.2.1+577.g43750186 (installed: the image's ug 0.2.1 predates ug cloud)"
    )
    (build_dir,) = local_ug.built_into
    assert not build_dir.exists()


def test_failed_local_build_stops_before_any_sandbox(fake, local_ug, headless_launch):
    local_ug.dirty = " M src/ucode/cloud.py\n"
    local_ug.build_returncode = 1
    result = headless("--ug-version", "local")
    assert result.exit_code == 1
    assert "Could not build this machine's ug" in plain(result.stderr)
    assert fake.created_names == [] and fake.remote_commands == []
    assert not local_ug.built_into[0].exists()


@_POSIX_ONLY
def test_wheel_install_of_a_file_that_still_exists_uses_that_file(
    fake, local_ug, headless_launch, tmp_path
):
    wheel = tmp_path / local_ug.wheel_name
    wheel.write_bytes(b"PK-installed-wheel")
    local_ug.direct_url = {"url": f"file://{wheel}", "archive_info": {"hash": "sha256=x"}}
    result = headless()
    assert result.exit_code == 0, result.output
    assert fake.uploads == {wheel.name: b"PK-installed-wheel"}
    assert local_ug.build_calls == []


@pytest.mark.parametrize(
    "direct_url",
    [
        None,
        {"url": "file:///gone/unity_gateway-0.2.1-py3-none-any.whl", "archive_info": {}},
        {"url": "file:///gone/checkout", "dir_info": {"editable": True}},
        {"url": "https://github.com/someone/fork", "vcs_info": {"vcs": "git", "commit_id": HEAD}},
    ],
    ids=["no-source-recorded", "deleted-wheel", "deleted-checkout", "foreign-git-source"],
)
def test_unidentifiable_local_ug_fails_with_guidance_before_any_sandbox(
    fake, local_ug, headless_launch, direct_url
):
    """Scenario: nothing says which ug build this machine runs (for example a wheel installed from
    a temp file that is gone), and `local` names the build explicitly. Expected: refuse, say how
    to fix it, and create nothing."""
    local_ug.direct_url = direct_url
    result = headless("--ug-version", "local")
    assert result.exit_code == 1
    message = plain(result.stderr)
    assert "ug upgrade" in message and "--ug-version 0.2.1" in message
    assert "git:<ref>" in message and "--ug-version image" in message
    assert fake.created_names == [] and fake.remote_commands == []


def test_non_editable_install_from_a_moved_on_checkout_is_not_guessed(
    fake, local_ug, headless_launch
):
    local_ug.direct_url = {"url": f"file://{local_ug.checkout}", "dir_info": {}}
    local_ug.head = "f" * 40
    result = headless("--ug-version", "local")
    assert result.exit_code == 1
    assert "built from commit 43750186" in plain(result.stderr)
    assert fake.created_names == []


def test_index_install_of_a_final_release_installs_the_official_tag(
    fake, local_ug, headless_launch
):
    """Scenario: ug was installed with `uv tool install unity-gateway` (PYPI.md), which records no
    source of its own. Expected: the release's tag is confirmed on GitHub and installed from there,
    never from a package index."""
    local_ug.version = "0.2.1"
    local_ug.direct_url = None
    result = headless()
    assert result.exit_code == 0, result.output
    (script,) = fake.install_commands
    assert f"git+{OFFICIAL}@v0.2.1" in script
    assert "pypi" not in script.lower() and "--index" not in script
    assert local_ug.git_calls[-1][:2] == ["ls-remote", OFFICIAL]
    assert ug_line(result) == "Sandbox ug 0.2.1 (installed: the image's ug 0.2.1 predates ug cloud)"


@pytest.mark.parametrize(
    "version", ["9.9.9", "0.2.1+577.g43750186"], ids=["no-such-tag", "dev-build"]
)
def test_unpublished_or_dev_version_without_a_source_refuses_with_guidance(
    fake, local_ug, headless_launch, version
):
    """Scenario: the installed ug records no source and is either a release GitHub has no tag for or
    a dev build, and `local` names the build explicitly. Expected: refuse before creating a
    Sandbox, with the reinstall guidance."""
    local_ug.version = version
    local_ug.direct_url = None
    result = headless("--ug-version", "local")
    assert result.exit_code == 1
    message = plain(result.stderr)
    assert "ug upgrade" in message and "--ug-version 0.2.1" in message
    assert "git:<ref>" in message and "--ug-version image" in message
    assert fake.created_names == [] and fake.remote_commands == []


@pytest.mark.parametrize(
    ("spec", "needle", "line"),
    [
        ("0.2.1", "git+https://github.com/databricks/unity-gateway@v0.2.1", "installed 0.2.1"),
        ("git:main", "git+https://github.com/databricks/unity-gateway@main", "installed git:main"),
        (
            "git:rohit.a/x+y",
            "git+https://github.com/databricks/unity-gateway@rohit.a/x+y",
            "installed git:rohit.a/x+y",
        ),
    ],
)
def test_explicit_release_or_git_ref_installs_it_without_inspecting_local_ug(
    fake, headless_launch, spec, needle, line
):
    result = headless("--ug-version", spec)
    assert result.exit_code == 0, result.output
    (script,) = fake.install_commands
    assert needle in script
    assert ug_line(result).endswith(f"({line})")


def test_option_beats_environment_and_environment_beats_default(fake, monkeypatch, headless_launch):
    monkeypatch.setenv(cloud_version.ENV_VAR, "0.2.1")
    assert headless("--ug-version", "image").exit_code == 0
    assert fake.install_commands == []
    assert headless().exit_code == 0
    assert "@v0.2.1" in fake.install_commands[0]
    assert headless("--ug-version", "git:main").exit_code == 0
    assert "@main" in fake.install_commands[1]


def test_bare_cloud_honours_the_ug_version_option_and_environment(fake, monkeypatch):
    """Scenario: `ug cloud` alone installs the same ug a named agent launch would."""
    interactive(monkeypatch)
    _managed_default(monkeypatch, None)
    monkeypatch.setenv(cloud_version.ENV_VAR, "git:main")
    assert invoke("--profile", "test", "--ug-version", "0.2.1").exit_code == 0
    assert "@v0.2.1" in fake.install_commands[0]
    assert invoke("--profile", "test").exit_code == 0
    assert "@main" in fake.install_commands[1]


def test_bare_cloud_rejects_an_unsafe_ug_version_before_any_sandbox(fake, monkeypatch):
    interactive(monkeypatch)
    result = invoke("--profile", "test", "--ug-version", "0.2.1; id")
    assert result.exit_code == 2, result.output
    assert fake.created_names == [] and fake.session_argv is None


def test_matching_managed_ug_is_reused_without_installing(fake, headless_launch):
    """Scenario: a reused Sandbox already has this release installed by an earlier launch.
    Expected: one version check, no install, and the line says it already matched."""
    first = headless("--id", "existing", "--ug-version", "0.2.1")
    assert ug_line(first).endswith("(installed 0.2.1)")
    second = headless("--id", "existing", "--ug-version", "0.2.1")
    assert second.exit_code == 0, second.output
    assert len(fake.install_commands) == 1
    assert ug_line(second) == "Sandbox ug 0.2.1 (already matched)"


def test_different_release_or_unmarked_ug_is_reinstalled(fake, headless_launch):
    headless("--id", "existing", "--ug-version", "0.2.1")
    headless("--id", "existing", "--ug-version", "0.2.0")
    assert len(fake.install_commands) == 2
    # A managed ug nobody recorded cannot be trusted to be the requested build.
    fake.marker = None
    headless("--id", "existing", "--ug-version", "0.2.0")
    assert len(fake.install_commands) == 3


def test_marker_for_another_commit_does_not_count_as_a_match(fake, local_ug, headless_launch):
    headless("--id", "existing")
    local_ug.head = "a" * 40
    result = headless("--id", "existing")
    assert len(fake.install_commands) == 2
    assert f"@{'a' * 40}" in fake.install_commands[1]
    assert ug_line(result).endswith("(installed: the image's ug 0.2.1 predates ug cloud)")


def test_branch_refs_are_always_reinstalled_because_they_move(fake, headless_launch):
    headless("--id", "existing", "--ug-version", "git:main")
    headless("--id", "existing", "--ug-version", "git:main")
    assert len(fake.install_commands) == 2


def test_local_wheel_is_reused_only_for_identical_contents(fake, local_ug, headless_launch):
    local_ug.dirty = " M src/ucode/cloud.py\n"
    headless("--id", "existing")
    result = headless("--id", "existing")
    assert len(fake.install_commands) == 1
    assert ug_line(result) == (
        "Sandbox ug 0.2.1+577.g43750186 (already matched: the image's ug 0.2.1 predates ug cloud)"
    )
    local_ug.wheel_bytes = b"PK-different-contents"
    headless("--id", "existing")
    assert len(fake.install_commands) == 2


def test_ug_that_reports_another_version_after_install_fails_closed(fake, headless_launch):
    """Scenario: the install succeeds but the Sandbox's ug reports a different version.
    Expected: no agent starts, no marker is left behind, and the Sandbox this run created is gone."""
    fake.installed_version = "0.1.0+d227798"
    result = headless("--ug-version", "0.2.1")
    assert result.exit_code == 1
    assert "reports version 0.1.0+d227798" in plain(result.stderr)
    assert fake.child_commands == [] and fake.marker is None
    assert fake.deleted == ["test-sbx"]


def test_image_mode_runs_the_image_ug_on_a_reused_sandbox_with_a_managed_ug(fake, headless_launch):
    """Scenario: a reused Sandbox has a managed ug an earlier launch installed, and Debian's
    ~/.profile puts ~/.local/bin on PATH in a login shell. Expected: with --ug-version image the
    probe, the configure and the launch all run the image's ug, and the printed line says so."""
    fake.managed = {"version": "0.2.3+2.g01234567"}
    result = headless("--id", "existing", "--ug-version", "image")
    assert result.exit_code == 0, result.output
    assert fake.install_commands == []
    assert fake.probe_commands and all(
        cloud_version.STRIP_MANAGED_PATH in command for command in fake.probe_commands
    )
    assert "/usr/local/bin/ug" in fake.child_commands[-1]
    assert ".local/bin/ug" not in fake.child_commands[-1]
    assert ug_line(result) == "Sandbox ug 0.2.1 (from image)"


def test_image_mode_configure_also_avoids_the_managed_ug(fake, headless_launch):
    """Scenario: an unconfigured reused Sandbox with a managed ug on the login PATH, launched with
    --ug-version image. Expected: the repair configures with the image's ug, not the managed one."""
    fake.managed = {"version": "0.2.3+2.g01234567"}
    fake.probe = dict(MODERN_PAYLOAD, configured=False, workspace=None)
    fake.probe_after_configure = dict(MODERN_PAYLOAD)
    result = headless("--id", "existing", "--ug-version", "image")
    assert result.exit_code == 0, result.output
    (configure,) = fake.configure_commands
    assert cloud_version.STRIP_MANAGED_PATH in configure


def test_image_mode_refuses_when_the_sandbox_still_resolves_the_managed_ug(fake, headless_launch):
    """Scenario: an image puts ~/.local/bin on PATH by a route other than ~/.profile, so the probe
    still resolves a managed ug despite the strip. Expected: the launch refuses rather than
    quietly running the managed ug while claiming it is the image's."""
    fake.managed = {"version": "0.2.3+2.g01234567"}
    fake.probe = dict(
        MODERN_PAYLOAD, executable="/home/sandbox-agent/.local/bin/ug", version="0.2.3+2.g01234567"
    )
    result = headless("--id", "existing", "--ug-version", "image")
    assert result.exit_code == 1
    message = plain(result.stderr)
    assert "refused before the agent started" in message
    assert fake.child_commands == []


def test_install_failure_deletes_a_sandbox_this_run_created_and_names_github(fake, headless_launch):
    fake.install_error = (
        "error: Failed to fetch: https://github.com/databricks/unity-gateway\n"
        "  Could not resolve host: github.com"
    )
    result = headless("--ug-version", "git:main")
    assert result.exit_code == 1
    message = plain(result.stderr)
    assert "Could not install ug (git main)" in message
    assert "could not reach github.com" in message and "--ug-version image" in message
    assert fake.deleted == ["test-sbx"] and fake.child_commands == []


def test_install_failure_keeps_a_sandbox_selected_with_id(fake, headless_launch):
    fake.install_error = "error: no matching distribution"
    result = headless("--id", "existing", "--ug-version", "0.2.1")
    assert result.exit_code == 1
    assert fake.deleted == [] and "Sandbox retained: existing" in result.stderr
    assert "could not reach github.com" not in plain(result.stderr)


def test_install_that_times_out_names_its_source(fake, headless_launch, monkeypatch):
    original = fake.run

    def run(args, **kwargs):
        if args[0] == SSH and "uv tool install" in args[-1]:
            raise subprocess.TimeoutExpired(args, 300)
        return original(args, **kwargs)

    monkeypatch.setattr(cloud, "run", run)
    result = headless("--ug-version", "0.2.1")
    assert result.exit_code == 1
    assert (
        "(release 0.2.1)" in plain(result.stderr) and "timed out after 300 seconds" in result.stderr
    )
    assert fake.deleted == ["test-sbx"]


def test_wheel_corrupted_in_transit_is_not_installed(fake, local_ug, headless_launch):
    local_ug.dirty = " M src/ucode/cloud.py\n"
    fake.upload_corrupts = True
    result = headless()
    assert result.exit_code == 1
    assert fake.install_commands == [] and fake.managed is None
    assert fake.deleted == ["test-sbx"]


def test_every_remote_ug_command_uses_the_managed_ug(fake, headless_launch):
    """Scenario: the Sandbox is unconfigured, so the launch probes, configures, re-probes and
    launches. Expected: each of those resolves ug to ~/.local/bin, never to the image's copy."""
    fake.probe = dict(MODERN_PAYLOAD, configured=False, workspace=None, profile=None)
    fake.probe_after_configure = dict(MODERN_PAYLOAD)
    result = headless("--ug-version", "0.2.1")
    assert result.exit_code == 0, result.output
    prefix = 'export PATH="$HOME/.local/bin:$PATH"; '
    assert len(fake.probe_commands) == 2 and len(fake.configure_commands) == 1
    for command in [*fake.probe_commands, *fake.configure_commands, *fake.child_commands]:
        assert prefix in shlex.split(command)[2]
    assert MANAGED_UG in remote_argv(fake.child_commands[0])


def test_launch_through_an_image_ug_that_shadows_the_managed_one_is_refused(
    fake, headless_launch, monkeypatch
):
    monkeypatch.setattr(
        fake,
        "_probe",
        lambda command: _ok(
            json.dumps(dict(fake.probe, executable="/usr/local/bin/ug", protocol=2))
        ),
    )
    result = headless("--ug-version", "0.2.1")
    assert result.exit_code == 1
    assert "still resolves ug to the image's copy" in plain(result.stderr)
    assert fake.child_commands == [] and fake.deleted == ["test-sbx"]


def test_image_keeps_the_image_ug_and_current_behaviour(fake, headless_launch):
    """Scenario: a fresh Sandbox in image mode. Expected: nothing is installed, and the probe and
    launch run the image's ug; the probe removes ~/.local/bin from PATH so a managed ug from an
    earlier launch cannot shadow it."""
    result = headless("--ug-version", "image")
    assert result.exit_code == 0, result.output
    assert fake.install_commands == [] and fake.uploads == {}
    assert ug_line(result) == "Sandbox ug 0.2.1 (from image)"
    command = fake.child_commands[0]
    assert ".local/bin" not in command and "/usr/local/bin/ug" in command
    assert all(cloud_version.STRIP_MANAGED_PATH in c for c in fake.probe_commands)


def test_image_with_a_legacy_ug_refuses_a_local_config_and_points_at_local(fake, headless_launch):
    """Scenario: the user's report. A legacy image ug cannot report config; this machine has one.
    Expected: the same refusal as before, now naming the option that fixes it."""
    fake.legacy_image = True
    fake.local_listing = [coding_agent_config()]
    result = headless("--ug-version", "image")
    assert result.exit_code == 1
    message = plain(result.stderr)
    assert "this Sandbox image's ug cannot report its config" in message
    assert "--ug-version local" in message
    assert fake.child_commands == [] and fake.install_commands == []
    assert ug_line(result).startswith("Sandbox ug ") and ug_line(result).endswith("(from image)")


def test_auto_fallback_on_a_legacy_image_installs_and_matches_the_config(
    fake, local_ug, headless_launch
):
    """Scenario: the legacy image of the user's report, this machine applying a workspace config.
    Expected: the default falls back to this machine's build, the Sandbox then reports and
    matches the config receipt, and the agent launches through the installed ug."""
    raw = coding_agent_config()
    fake.local_listing = [raw]
    fake.legacy_image = True
    fake.probe = dict(MODERN_PAYLOAD, cac=receipt_for(raw))
    result = headless()
    assert result.exit_code == 0, result.output
    assert "predates ug cloud-probe" not in result.output
    assert "matches local" in plain(result.stderr)
    assert ug_line(result) == (
        "Sandbox ug 0.2.1+999.g43750186 (installed: the image's ug 0.2.0 predates ug cloud)"
    )
    assert MANAGED_UG in remote_argv(fake.child_commands[0])
    assert fake.deleted == ["test-sbx"]


def test_the_ug_line_goes_to_stderr_and_headless_stdout_stays_clean(
    fake, local_ug, monkeypatch, capsys
):
    """Drives launch() directly so stdout and stderr are separate streams."""
    interactive(monkeypatch, False)
    cloud.launch(
        SimpleNamespace(obj=(None, "test", None, "/tmp/project"), args=["-p", "hi"]), "claude"
    )
    out, err = capsys.readouterr()
    assert out == ""
    assert "Sandbox ug " in err and "predates ug cloud" in err
    assert fake.install_commands


def test_resume_keeps_the_ug_version_choice(fake, monkeypatch):
    interactive(monkeypatch)
    _save_claude_pointer(fake)
    result = invoke(
        "--profile",
        "test",
        "--directory",
        "/tmp/project",
        "--ug-version",
        "0.2.1",
        "resume",
        "claude",
    )
    assert result.exit_code == 0, result.output
    assert "@v0.2.1" in fake.install_commands[0]
    assert ug_line(result) == "Sandbox ug 0.2.1 (installed 0.2.1)"


def test_every_command_prints_the_preview_notice_once(fake, monkeypatch):
    handoff = Mock()
    monkeypatch.setattr(cloud, "exec_or_spawn", handoff)
    result = invoke("--profile", "test", "list")
    assert result.exit_code == 0, result.output
    # Rich wraps and colors to the terminal; compare the words, not the layout.
    text = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert text.count(cloud.PREVIEW_NOTICE) == 1
    # Help renders without running the callback, so it never carries the notice.
    assert cloud.PREVIEW_NOTICE not in invoke("--help").output


def test_preview_notice_is_one_line_on_stderr(capsys):
    cloud._preview_notice()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert re.sub(r"\x1b\[[0-9;]*m", "", captured.err) == f"{cloud.PREVIEW_NOTICE}\n"


def test_preview_notice_quiet_at_startup(capsys, monkeypatch):
    # Quiet startup hides routine status, and this notice is routine.
    monkeypatch.setenv(ui.QUIET_STARTUP_ENV, "1")
    cloud._preview_notice()
    assert capsys.readouterr().err == ""


# A custom Sandbox image: `--image-uri` / UG_CLOUD_IMAGE_URI.

IMAGE = "main.agents.agent-base:v1"
REAL_CREATE_SANDBOX = cloud.create_sandbox


def _recorded_create(monkeypatch, t, *, persistent):
    """Run the real create_sandbox against a stand-in process; returns the argv it started."""
    started = []

    def start(args, **kwargs):
        started.append(args)
        return subprocess.Popen(
            [sys.executable, "-c", "import json; print(json.dumps(dict(name='sandboxes/x')))"],
            **kwargs,
        )

    monkeypatch.setattr(cloud, "popen", start)
    monkeypatch.setattr(cloud, "databricks_cli_path", lambda: "databricks")
    cloud.create_sandbox(t, "ug-cloud-claude-abcdef12", persistent=persistent)
    return started[0]


@pytest.mark.parametrize(
    ("image", "persistent"),
    [(None, True), (None, False), (IMAGE, True), (IMAGE, False)],
)
def test_create_posts_explicit_storage_and_optional_image(monkeypatch, image, persistent):
    """An ephemeral request must say so: the service may default a silent create to persistent."""
    t = cloud.Target(
        "https://test.cloud.databricks.com", "test", None, "/tmp/project", image_uri=image
    )
    argv = _recorded_create(monkeypatch, t, persistent=persistent)
    assert argv[:4] == [
        "databricks",
        "api",
        "post",
        "/api/2.0/sandboxes?sandbox_id=ug-cloud-claude-abcdef12",
    ]
    assert argv[argv.index("-p") + 1] == "test"
    body = json.loads(argv[argv.index("--json") + 1])
    assert body["spec"]["storage"] == {"persistence_enabled": persistent}
    assert body["spec"]["compute"] == {"inactivity_timeout": "600s"}
    if image is None:
        assert "environment" not in body["spec"]
    else:
        assert body["spec"]["environment"] == {"image_uri": image}
    # The unique name stays the display name, so reconcile-by-name finds the Sandbox as before.
    assert body["display_name"] == "ug-cloud-claude-abcdef12"


def _launch_with_real_create(fake, monkeypatch):
    """Keep the fake CLI and SSH, but run the real create_sandbox; returns each POST body sent."""
    bodies = []
    spawn_session = fake.spawn_session

    def start(args, **kwargs):
        if args[:3] == ["databricks", "api", "post"]:
            bodies.append(json.loads(args[args.index("--json") + 1]))
            code = (
                "import json; print(json.dumps(dict(name='sandboxes/test-sbx',"
                "status=dict(state='SANDBOX_STATE_RUNNING'))))"
            )
            return subprocess.Popen([sys.executable, "-c", code], **kwargs)
        return spawn_session(args, **kwargs)

    monkeypatch.setattr(cloud, "create_sandbox", REAL_CREATE_SANDBOX)
    monkeypatch.setattr(cloud, "popen", start)
    return bodies


@pytest.mark.parametrize(
    ("args", "headless", "persistent"),
    [
        (["--profile", "test", "--ephemeral", "claude"], False, False),
        (["--profile", "test", "claude", "-p", "hi"], True, False),
        (["--profile", "test", "claude"], False, True),
    ],
)
def test_launch_always_sends_explicit_persistence(fake, monkeypatch, args, headless, persistent):
    interactive(monkeypatch, not headless)
    bodies = _launch_with_real_create(fake, monkeypatch)
    result = invoke(*args)
    assert result.exit_code == 0, result.output
    assert [b["spec"]["storage"] for b in bodies] == [{"persistence_enabled": persistent}]


def _pending_create(fake, monkeypatch):
    real_create = fake.create
    pending = json.dumps(
        {"name": "sandboxes/test-sbx", "status": {"state": "SANDBOX_STATE_PENDING"}}
    )
    monkeypatch.setattr(
        cloud,
        "create_sandbox",
        lambda t, name, *, persistent: (real_create(t, name, persistent=persistent), pending)[1],
    )
    monkeypatch.setattr(cloud.time, "sleep", lambda _s: None)


@pytest.mark.parametrize(
    ("states", "polls"),
    [(["SANDBOX_STATE_PENDING", "SANDBOX_STATE_RUNNING"], 2), (["SANDBOX_STATE_RUNNING"], 1)],
)
def test_pending_create_waits_for_running_before_the_first_remote_command(
    fake, monkeypatch, states, polls
):
    interactive(monkeypatch, False)
    _pending_create(fake, monkeypatch)
    fake.sandbox_states = list(states)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert fake.api_gets == ["/api/2.0/sandboxes/test-sbx"] * polls
    # Nothing reaches the Sandbox until it is Running, then the launch proceeds.
    assert fake.commands_at_poll == [0] * polls
    assert fake.remote_commands and not fake.sandbox_states


@pytest.mark.parametrize(
    "states",
    [
        ["ERROR", "ERROR", "SANDBOX_STATE_RUNNING"],
        # A success between failures resets the count, so 4 failures in all are still tolerated.
        ["ERROR", "ERROR", "SANDBOX_STATE_PENDING", "ERROR", "ERROR", "SANDBOX_STATE_RUNNING"],
    ],
)
def test_startup_poll_tolerates_blips_and_resets_after_a_success(fake, monkeypatch, states):
    interactive(monkeypatch, False)
    _pending_create(fake, monkeypatch)
    fake.sandbox_states = list(states)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert len(fake.api_gets) == len(states) and not fake.sandbox_states
    assert fake.remote_commands  # The launch went on to use the Sandbox.


def test_third_consecutive_poll_failure_surfaces_and_deletes_the_sandbox(fake, monkeypatch):
    interactive(monkeypatch, False)
    _pending_create(fake, monkeypatch)
    fake.sandbox_states = ["ERROR", "ERROR", "ERROR", "SANDBOX_STATE_RUNNING"]
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1
    assert "Could not check Sandbox test-sbx startup" in plain(result.output)
    assert fake.deleted == ["test-sbx"] and not fake.remote_commands
    assert fake.sandbox_states == ["SANDBOX_STATE_RUNNING"]  # Polling stopped at the third.


def test_create_that_stops_during_startup_is_a_clear_error_and_cleans_up(fake, monkeypatch):
    interactive(monkeypatch, False)
    _pending_create(fake, monkeypatch)
    fake.sandbox_states = ["SANDBOX_STATE_PENDING", "SANDBOX_STATE_STOPPED"]
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1
    assert "stopped during startup" in plain(result.output)
    assert fake.deleted == ["test-sbx"] and not fake.remote_commands


def test_slow_startup_times_out_with_the_last_state_and_cleans_up(fake, monkeypatch):
    interactive(monkeypatch, False)
    _pending_create(fake, monkeypatch)
    # Unbounded, so no other caller of the shared stdlib clock can exhaust it.
    clock = itertools.count(0, 100)
    monkeypatch.setattr(cloud.time, "monotonic", lambda: next(clock))
    fake.sandbox_states = ["SANDBOX_STATE_PENDING"] * 50
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 1
    assert "did not reach Running" in plain(result.output) and "PENDING" in result.output
    assert fake.deleted == ["test-sbx"] and not fake.remote_commands


@pytest.mark.parametrize(("budget", "expected_timeouts"), [(1, []), (10, [8])])
def test_startup_wait_caps_sleep_and_poll_at_deadline(monkeypatch, budget, expected_timeouts):
    clock = [0.0]
    timeouts = []
    monkeypatch.setattr(cloud, "STARTUP_TIMEOUT_SECONDS", budget)
    monkeypatch.setattr(cloud.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        cloud.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    monkeypatch.setattr(cloud, "databricks_cli_path", lambda: "databricks")

    def poll(args, **kwargs):
        timeout = kwargs["timeout"]
        timeouts.append(timeout)
        clock[0] += timeout
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(cloud, "run", poll)
    t = cloud.Target("https://test.cloud.databricks.com", "test", None, "/tmp/project")
    with pytest.raises(RuntimeError, match="did not reach Running"):
        cloud.wait_until_running(t, "test-sbx", {"status": {"state": "SANDBOX_STATE_PENDING"}})
    assert timeouts == expected_timeouts
    assert clock[0] == budget


def _failing_create(monkeypatch, message, *, code=None):
    """A create that fails like the CLI: its --debug response lines, then the `Error:` line."""
    response = (
        f'< HTTP/2.0 400 Bad Request\n<   "error_code": "{code}",\n<   "message": "{message}"\n'
        '>       "persistence_enabled": true\n'
        if code
        else ""
    )
    script = (
        f"import sys; sys.stderr.write({response!r}); "
        f"print({'Error: ' + message!r}, file=sys.stderr); sys.exit(1)"
    )
    started = []

    def start(args, **kwargs):
        started.append(args)
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(cloud, "popen", start)
    monkeypatch.setattr(cloud, "databricks_cli_path", lambda: "databricks")
    return started


@pytest.mark.parametrize(
    "message",
    [
        "Persistent volumes are not enabled for this workspace. Use a sandbox with"
        " spec.storage.home_volume_persisted=false.",
        "spec.storage.persistence_enabled=true is not supported for this sandbox",
    ],
)
@pytest.mark.parametrize("image", [None, IMAGE])
def test_service_eligibility_refusal_of_persistence_is_recognised(monkeypatch, message, image):
    started = _failing_create(monkeypatch, message)
    t = cloud.Target(
        "https://test.cloud.databricks.com", "test", None, "/tmp/project", image_uri=image
    )
    with pytest.raises(cloud.PersistentStorageUnavailable) as refused:
        cloud.create_sandbox(t, "ug-cloud-claude-abcdef12", persistent=True)
    assert message in str(refused.value)
    if image:
        assert f"Could not create a Sandbox from image {image}" in str(refused.value)
    assert len(started) == 1  # create_sandbox itself never retries.
    # An ephemeral request is never a persistence refusal, whatever the text.
    with pytest.raises(RuntimeError) as other:
        cloud.create_sandbox(t, "ug-cloud-claude-abcdef12", persistent=False)
    assert not isinstance(other.value, cloud.PersistentStorageUnavailable)


@pytest.mark.parametrize(
    "message",
    [
        "Unknown field 'persistence_enabled' in spec.storage",
        "Cannot verify persistent volume eligibility. Retry later.",
        "Schema 'main.agents' not found.",
    ],
)
def test_other_create_errors_are_not_persistence_refusals(monkeypatch, message):
    _failing_create(monkeypatch, message)
    t = cloud.Target("https://test.cloud.databricks.com", "test", None, "/tmp/project")
    with pytest.raises(RuntimeError) as error:
        cloud.create_sandbox(t, "ug-cloud-claude-abcdef12", persistent=True)
    assert not isinstance(error.value, cloud.PersistentStorageUnavailable)
    assert message in str(error.value) and "--ephemeral" not in str(error.value)


@pytest.mark.parametrize("code", ["PERMISSION_DENIED", "INVALID_PARAMETER_VALUE"])
def test_reworded_refusal_is_recognised_by_error_code_and_persistence_mention(monkeypatch, code):
    _failing_create(monkeypatch, "Home persistence is unavailable for this workspace.", code=code)
    t = cloud.Target("https://test.cloud.databricks.com", "test", None, "/tmp/project")
    with pytest.raises(cloud.PersistentStorageUnavailable):
        cloud.create_sandbox(t, "ug-cloud-claude-abcdef12", persistent=True)


@pytest.mark.parametrize(
    ("code", "message"),
    [
        # The transient eligibility check mentions persistence but is not a refusal.
        ("TEMPORARILY_UNAVAILABLE", "Cannot verify persistent volume eligibility. Retry later."),
        # An unknown field is a client error that also says persistence_enabled.
        ("INVALID_PARAMETER_VALUE", "Cannot find field: persistence_enabled in message Storage"),
        # The right code without a persistence mention is some other refusal.
        ("PERMISSION_DENIED", "You do not have access to this workspace."),
    ],
)
def test_error_code_match_ignores_transient_field_and_unrelated_errors(monkeypatch, code, message):
    _failing_create(monkeypatch, message, code=code)
    t = cloud.Target("https://test.cloud.databricks.com", "test", None, "/tmp/project")
    with pytest.raises(RuntimeError) as error:
        cloud.create_sandbox(t, "ug-cloud-claude-abcdef12", persistent=True)
    assert not isinstance(error.value, cloud.PersistentStorageUnavailable)


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["claude"], "ug cloud --profile test --ephemeral claude."),
        (["codex"], "ug cloud --profile test --ephemeral codex."),
        (
            ["--directory", "/work space", "--image-uri", IMAGE, "codex"],
            f"ug cloud --profile test --ephemeral --image-uri {IMAGE} "
            "--directory '/work space' codex.",
        ),
        (
            ["--ug-version", "image", "codex"],
            "ug cloud --profile test --ephemeral --ug-version image codex.",
        ),
    ],
)
def test_storage_notice_hint_selects_the_same_target(fake, local_ug, monkeypatch, args, expected):
    interactive(monkeypatch)
    # The default image's ug takes the install fallback; describe this machine so that needs no
    # uv build, which a commit on a pull request would otherwise trigger.
    local_ug.direct_url = {
        "url": OFFICIAL,
        "vcs_info": {"vcs": "git", "commit_id": HEAD, "requested_revision": "main"},
    }
    monkeypatch.setenv(cloud_version.ENV_VAR, "auto")
    fake.probe = dict(MODERN_PAYLOAD, protocol=cloud_probe.CAC_PROTOCOL)
    result = invoke("--profile", "test", *args)
    assert result.exit_code == 0, result.output
    assert expected in plain(result.stderr)
    assert "ug cloud --profile test delete test-sbx" in plain(result.stderr)


def test_refused_persistence_retries_once_as_ephemeral_with_a_visible_warning(fake, monkeypatch):
    interactive(monkeypatch)
    fake.create_failures = [cloud.PersistentStorageUnavailable("not enabled")]
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 0, result.output
    assert fake.created_persistence == [True, False]
    assert fake.created_names[0] == fake.created_names[1]
    message = plain(result.stderr)
    assert "doesn't allow persistent Sandbox storage" in message
    assert "lost when it stops" in message
    assert "billed until you delete" not in message
    assert not fake.deleted


@pytest.mark.parametrize(
    ("failure", "exit_code"), [(cloud.CreateTimedOut("timed out"), 1), (KeyboardInterrupt(), 130)]
)
def test_failed_ephemeral_retry_reconciles_and_deletes_created_sandbox(
    fake, monkeypatch, failure, exit_code
):
    interactive(monkeypatch)
    real_create = fake.create
    fake.create_failures = [cloud.PersistentStorageUnavailable("not enabled")]

    def create(t, name, *, persistent):
        if persistent:
            return real_create(t, name, persistent=persistent)
        fake.created_names.append(name)
        fake.created_persistence.append(persistent)
        fake.rows = (fake.rows or []) + [{"name": "sandboxes/late-one", "display_name": name}]
        raise failure

    monkeypatch.setattr(cloud, "create_sandbox", create)
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == exit_code
    assert fake.created_persistence == [True, False]
    assert fake.created_names[0] == fake.created_names[1]
    assert fake.deleted == ["late-one"]


@pytest.mark.parametrize(
    "failure", [RuntimeError("workspace rejected the request"), cloud.CreateTimedOut("t")]
)
def test_other_create_failures_never_fall_back_to_ephemeral(fake, monkeypatch, failure):
    interactive(monkeypatch)
    fake.create_failures = [failure]
    result = invoke("--profile", "test", "claude")
    assert result.exit_code == 1
    assert fake.created_persistence == [True]
    assert "doesn't allow persistent Sandbox storage" not in plain(result.output)


def test_ephemeral_request_refused_by_the_service_is_not_retried(fake, monkeypatch):
    interactive(monkeypatch)
    fake.create_failures = [RuntimeError("rejected")]
    result = invoke("--profile", "test", "--ephemeral", "claude")
    assert result.exit_code == 1 and fake.created_persistence == [False]


def test_image_create_failure_names_the_image_and_the_service_reason(monkeypatch):
    code = "import sys; print(\"Error: Schema 'main.agents' not found.\", file=sys.stderr); sys.exit(1)"
    monkeypatch.setattr(
        cloud,
        "popen",
        lambda args, **kwargs: subprocess.Popen([sys.executable, "-c", code], **kwargs),
    )
    monkeypatch.setattr(cloud, "databricks_cli_path", lambda: "databricks")
    t = cloud.Target(
        "https://test.cloud.databricks.com", None, None, "/tmp/project", image_uri=IMAGE
    )
    with pytest.raises(RuntimeError) as error:
        cloud.create_sandbox(t, "ug-cloud-claude-abcdef12", persistent=False)
    assert IMAGE in str(error.value) and "Schema 'main.agents' not found" in str(error.value)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_interactive_custom_image_keeps_home_and_warns_about_storage(fake, monkeypatch, agent):
    interactive(monkeypatch)
    result = invoke("--profile", "test", "--image-uri", IMAGE, agent)
    assert result.exit_code == 0, result.output
    assert fake.created_images == [IMAGE] and fake.created_persistence == [True]
    assert "billed until you delete" in plain(result.stderr)
    assert fake.deleted == []


def test_image_option_reaches_creation_and_is_shown(fake, headless_launch):
    result = headless("--image-uri", IMAGE)
    assert result.exit_code == 0, result.output
    assert fake.created_images == [IMAGE] and fake.created_persistence == [False]
    assert fake.deleted == ["test-sbx"]
    assert f"Sandbox: test-sbx (image {IMAGE})" in result.stderr


def test_image_environment_variable_is_the_default_and_the_option_wins(
    fake, headless_launch, monkeypatch
):
    monkeypatch.setenv(cloud.IMAGE_URI_ENV_VAR, IMAGE)
    assert headless().exit_code == 0
    assert headless("--image-uri", "main.other.img:v2").exit_code == 0
    assert fake.created_images == [IMAGE, "main.other.img:v2"]


def test_no_image_creates_from_the_default_image_and_shows_none(fake, headless_launch):
    result = headless()
    assert result.exit_code == 0, result.output
    assert fake.created_images == [None]
    assert "(image " not in result.stderr


def test_image_with_id_is_refused_before_any_sandbox_call(fake, headless_launch):
    result = headless("--id", "existing", "--image-uri", IMAGE)
    assert result.exit_code == 2, result.output
    assert "--image-uri" in result.stderr and "existing Sandbox" in plain(result.stderr)
    assert fake.created_names == [] and fake.child_commands == [] and fake.deleted == []


def test_image_with_resume_is_refused_before_any_sandbox_call(fake, monkeypatch):
    interactive(monkeypatch)
    result = invoke("--profile", "test", "--image-uri", IMAGE, "resume")
    assert result.exit_code == 2, result.output
    assert fake.created_names == [] and fake.session_argv is None


def test_image_environment_default_does_not_block_reusing_a_sandbox(
    fake, headless_launch, monkeypatch
):
    monkeypatch.setenv(cloud.IMAGE_URI_ENV_VAR, IMAGE)
    result = headless("--id", "existing")
    assert result.exit_code == 0, result.output
    assert fake.created_names == [] and fake.child_commands
    assert cloud.IMAGE_URI_ENV_VAR in result.stderr


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "agent-base",
        "main.agents.agent-base",
        "main.agents:v1",
        "a.b.c:",
        "a.b.c:t g",
        "ghcr.io/org/img:v1",
        "main.agents.base:v1\nx",
    ],
)
def test_malformed_image_is_rejected_before_any_sandbox_call(fake, headless_launch, bad):
    result = headless("--image-uri", bad)
    assert result.exit_code == 2, result.output
    assert "--image-uri" in result.stderr
    assert fake.created_names == []


def test_image_is_not_checked_for_commands_that_do_not_launch(fake, monkeypatch):
    monkeypatch.setenv(cloud.IMAGE_URI_ENV_VAR, "not-an-image")
    result = invoke("--profile", "test", "list")
    assert result.exit_code == 0, result.output


def test_custom_image_without_ug_gets_the_matching_ug_installed(fake, local_ug, headless_launch):
    """Scenario: a custom image has no ug at all. Expected: `auto` treats it as too old and
    installs this machine's build, then launches with it."""
    fake.image_ug_missing = True
    result = headless("--image-uri", IMAGE)
    assert result.exit_code == 0, result.output
    assert fake.install_commands
    assert MANAGED_UG in remote_argv(fake.child_commands[0])
    assert ug_line(result).startswith("Sandbox ug ") and "no usable ug" in ug_line(result)


def test_custom_image_without_uv_fails_with_an_actionable_message(fake, local_ug, headless_launch):
    """Scenario: a custom image has no ug and no uv. Expected: one clear message naming the cause
    and the remedy, no traceback, and the Sandbox this run created is deleted."""
    fake.image_ug_missing = True
    fake.install_error = "uv is not installed in this Sandbox."
    result = headless("--image-uri", IMAGE)
    assert result.exit_code == 1
    message = plain(result.stderr)
    assert "has no uv" in message and "default agent image" in message
    assert "Traceback" not in result.stderr
    assert fake.child_commands == [] and fake.deleted == ["test-sbx"]


def test_image_ug_version_without_ug_refuses_clearly(fake, headless_launch):
    """Scenario: `--ug-version image` on a custom image that has no ug. Expected: a refusal that
    says what to change, before any agent starts."""
    fake.image_ug_missing = True
    result = headless("--image-uri", IMAGE, "--ug-version", "image")
    assert result.exit_code == 1
    message = plain(result.stderr)
    assert "must provide ug" in message and "--ug-version auto" in message
    assert fake.child_commands == [] and fake.deleted == ["test-sbx"]


@pytest.mark.parametrize("tty", [False, True])
@pytest.mark.parametrize(
    ("args", "default", "agent"),
    [
        ([], None, "claude"),
        ([], "codex", "codex"),
        (["claude"], "codex", "claude"),
        (["codex"], None, "codex"),
        (["claude", "--model", "sonnet"], None, "claude"),
        (["codex", "--model", "example-model"], None, "codex"),
        (["codex", "--profile", "review"], None, "codex"),
    ],
)
def test_prompt_starts_resumable_session(fake, monkeypatch, args, default, agent, tty):
    interactive(monkeypatch, tty)
    _managed_default(monkeypatch, default)
    fake.terminal_status = _ok("live\n")
    prompt = "Explain exec and review #142; $(echo ignored)\nsecond line"
    result = invoke("--profile", "test", *args, prompt)
    assert result.exit_code == 0, result.output
    terminal = result.stdout.strip()
    assert cloud_saved.ID.fullmatch(terminal)
    assert f"resume {terminal}" in result.stderr
    assert fake.created_persistence == [True] and not fake.deleted
    assert not fake.session_argv
    assert all("Explain exec" not in cmd for cmd in fake.remote_commands)
    assert "new-session -d" in fake.child_commands[0] and "Explain exec" in fake.child_commands[0]
    assert json.loads(bytes.fromhex(fake.terminal_metadata[terminal]))[0] == agent
    # A different client with no shortcut can go straight to the original terminal.
    cloud.session_path(fake.target(), agent).unlink()
    fake.rows = [_running("test-sbx")]
    fake.terminal_sandboxes[terminal] = ("test-sbx",)
    fake.terminal_states[terminal] = "agent:0:Review"
    interactive(monkeypatch)
    resumed = invoke("--profile", "test", "resume", terminal)
    assert resumed.exit_code == 0, resumed.output
    assert terminal in fake.session_argv[-1] and "attach-session" in fake.session_argv[-1]
    assert len(fake.created_names) == 1 and not fake.deleted


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_interactive_id_resumes_exact_live_session(fake, monkeypatch, agent):
    interactive(monkeypatch)
    first = invoke("--profile", "test", "--id", "existing", agent)
    term = re.search(r"Session ID: ([a-f0-9]{32})", first.stderr)[1]
    second = invoke("--profile", "test", "--id", "existing", agent)
    other = re.search(r"Session ID: ([a-f0-9]{32})", second.stderr)[1]
    assert term != other
    fake.rows = [_running("existing")]
    fake.terminal_states = {term: "agent:0:Same title", other: "agent:0:Same title"}
    fake.terminal_status = _ok("live\n")
    result = invoke("--profile", "test", "resume", term)
    assert result.exit_code == 0, result.output
    assert term in fake.session_argv[-1] and other not in fake.session_argv[-1]


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_id_reopens_saved_session_after_stop(fake, monkeypatch, agent):
    interactive(monkeypatch)
    row = _persistent()
    fake.rows = [row]
    terminal, session = _bookmark(fake, row, agent, "First")
    _bookmark(fake, row, agent, "Second")
    pattern = ("*-" if agent == "codex" else "") + session + ".jsonl"
    fake.transcripts[pattern] = "/saved/session.jsonl"
    result = invoke("--profile", "test", "resume", terminal)
    assert result.exit_code == 0, result.output
    assert fake.started == ["existing"] and not fake.created_names
    assert f"Session ID: {terminal}" in result.stderr
    assert session in fake.session_argv[-1] and "--last" not in fake.session_argv[-1]
    # After a restart Codex can have a new terminal keyed by its native ID.
    claim = cloud_saved.claim_terminal(cloud_saved.namespace(row), agent, session)
    fake.rows = [_persistent(stopped=False)]
    fake.terminal_states[claim] = "agent:0:First"
    fake.terminal_status = _ok("live\n")
    again = invoke("--profile", "test", "resume", terminal)
    assert again.exit_code == 0 and f"Session ID: {terminal}" in again.stderr
    assert claim in fake.session_argv[-1] and "attach-session" in fake.session_argv[-1]


@pytest.mark.parametrize("missing", ["invalid", "a" * 32])
def test_id_never_falls_back_to_latest(fake, monkeypatch, missing):
    interactive(monkeypatch)
    cloud.atomic_write_json(cloud.session_path(fake.target(), "codex"), {"sandbox": "existing"})
    result = invoke("--profile", "test", "resume", missing)
    assert (
        result.exit_code != 0
        and not fake.created_names
        and not fake.started
        and not fake.session_argv
    )


@pytest.mark.parametrize(
    "code,state,cleanup", [(1, "never", True), (255, "unconfirmed", False), (0, "ended", False)]
)
def test_detached_failure_preserves_uncertain_handoffs(fake, code, state, cleanup):
    fake.child_returncode = code
    fake.terminal_status = _ok(state + "\n")
    result = invoke("--profile", "test", "codex", "Do something")
    assert result.exit_code != 0 and not result.stdout
    assert bool(fake.deleted) == cleanup
    if not cleanup:
        assert "resume " in result.stderr


def test_no_detached_fallback_to_a_blocking_launch(fake, monkeypatch):
    probe = fake._probe
    monkeypatch.setattr(fake, "_probe", lambda cmd: _ok("UG_TERMINAL=script\n" + probe(cmd).stdout))
    result = invoke("--profile", "test", "codex", "Explain this")
    assert result.exit_code != 0 and "tmux" in result.stderr
    assert fake.deleted == ["test-sbx"] and not fake.child_commands and not fake.session_argv


@_LINUX_ONLY
@pytest.mark.skipif(shutil.which("tmux") is None, reason="Needs tmux on the test host")
def test_detached_terminal_delivers_prompt_and_survives_submitter_exit(
    tmp_path, monkeypatch, short_home
):
    home = short_home()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(home / ".ug-cloud"))
    terminal = uuid.uuid4().hex
    target = cloud.Target(WORKSPACE, None, None, str(tmp_path), detached=True)
    prompt = "Review 'one'; $(touch unexpected)\nline two"
    program = """
import sys
from pathlib import Path
assert sys.stdin.isatty()
Path('prompt').write_text(sys.argv[1])
Path('reply').write_text(input())
"""
    cmd = cloud.remote_command(
        target, [sys.executable, "-c", program, prompt], tty=True, terminal=terminal, agent="codex"
    )
    tmux = cloud.tmux_argv(terminal)
    try:
        # Skip the login profile to keep this tmux server in the test's private home.
        subprocess.run(["bash", "-s"], input=shlex.split(cmd)[2], text=True, timeout=10, check=True)
        subprocess.run(
            [*tmux, "send-keys", "-t", "=agent:", "more", "Enter"], timeout=5, check=True
        )
        end = time.monotonic() + 8
        while time.monotonic() < end and not (tmp_path / "reply").exists():
            time.sleep(0.05)
        assert (tmp_path / "prompt").read_text() == prompt
        assert (tmp_path / "reply").read_text() == "more"
        assert not (tmp_path / "unexpected").exists()
    finally:
        subprocess.run([*tmux, "kill-server"], capture_output=True, timeout=5)
