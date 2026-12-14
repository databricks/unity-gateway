"""Component coverage of ug cloud transport and lifecycle; does not claim live inference.

The fake CLI and remote below model the Databricks CLI's documented `sandbox` output and OpenSSH
argv handling. Assertions check what the user or the Sandbox would observe, not call counts.
"""

import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rich.panel import Panel
from typer.testing import CliRunner

from ucode import cloud, cloud_compat, cloud_probe, cloud_remote, ui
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


def _ok(stdout: str = "", returncode: int = 0, stderr: str = ""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class FakeCloud:
    """Fake Databricks CLI, OpenSSH and remote ug. Records what would reach the Sandbox."""

    def __init__(self, monkeypatch, tmp_path):
        self.rows: list[dict] | None = [{"name": "sandboxes/existing"}]
        self.deleted: list[str] = []
        self.created_names: list[str] = []
        self.child_commands: list[str] = []
        self.configure_commands: list[str] = []
        self.probe = dict(MODERN_PAYLOAD)
        self.probe_after_configure: dict | None = None
        self.legacy_image = False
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
        self.state: dict = {}

        monkeypatch.setattr(cloud, "SESSION_DIR", tmp_path / "sessions")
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

    def create(self, t, name):
        self.created_names.append(name)
        self.rows = (self.rows or []) + [{"name": "sandboxes/test-sbx", "display_name": name}]
        return json.dumps({"name": "sandboxes/test-sbx", "display_name": name})

    def exec(self, argv):
        self.exec_argv = argv

    def spawn_session(self, argv, **kwargs):
        self.session_argv = argv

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
        if "cloud-probe" in command or "python3" in command and "credential_available" in command:
            return self._probe(command)
        if "ug configure" in command or "'configure'" in command or " configure " in command:
            self.configure_commands.append(command)
            if self.probe_after_configure is not None:
                self.probe = self.probe_after_configure
            return _ok()
        if "find " in command:
            # Only the exact saved `<session>.jsonl` exists remotely, as on a real Sandbox.
            match = re.search(r"-name (\S+\.jsonl)", command)
            name = match[1].strip("'\"") if match else ""
            self.find_names.append(name)
            return _ok(self.transcripts.get(name, ""))
        if "mkdir -p -- " in command:
            self.child_commands.append(command)
            self.child_stdin = kwargs.get("stdin")
            if self.on_child:
                self.on_child()
            return _ok(returncode=self.child_returncode)
        return _ok()

    def _probe(self, command):
        if self.on_probe:
            self.on_probe()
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
                    }
                )
            )
        payload = dict(self.probe)
        payload["credential_available"] = not self.credentials_missing
        return _ok(json.dumps(payload))

    def _cli(self, args):
        if "--version" in args:
            return _ok("Databricks CLI v1.31.0\n")
        if args[-1] == "-G":
            return _ok(G_CONFIG)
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
    assert "ProxyCommand=databricks sandbox ssh test-sbx --proxy --profile test" in argv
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
    monkeypatch.setattr(cloud, "checked", lambda t, args: config)
    endpoint = cloud.ssh_endpoint(fake.target(), "test-sbx")
    argv = endpoint.argv("true", tty=False)
    assert "UserKnownHostsFile=/home/rohit a/.ssh/sandbox/known_hosts /home/u/.ssh/other" in argv


@pytest.mark.parametrize("missing", ["proxycommand", "hostkeyalias", "userknownhostsfile"])
def test_ssh_endpoint_fails_closed_without_the_cli_host_key_settings(fake, monkeypatch, missing):
    """S3: without the CLI's proxy and host-key pin, connecting would weaken the check."""
    config = "\n".join(line for line in G_CONFIG.splitlines() if not line.startswith(missing + " "))
    monkeypatch.setattr(cloud, "checked", lambda t, args: config)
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
    monkeypatch.setattr(cloud, "checked", lambda t, args: "\n".join(lines))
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
    assert script.startswith(
        "mkdir -p -- '/tmp/a; touch nope' && cd -- '/tmp/a; touch nope' && exec "
    )
    assert "TERM_PROGRAM=test; $(touch /tmp/nope)" in script
    assert "stty rows 30 cols 100" in script
    assert "UCODE_QUIET_STARTUP=1" in script


def test_terminal_type_fallback(monkeypatch):
    monkeypatch.delenv("TERM", raising=False)
    t = cloud.Target("https://test.cloud.databricks.com", None, None, "/tmp/project")
    command = cloud.remote_command(
        t, cloud.modern_launch_argv("claude", [], t.host, "/usr/local/bin/ug"), tty=True
    )
    assert "TERM=xterm-256color" in command


# Launch lifecycle: Sandboxes this run creates are removed unless the agent takes them.


def test_headless_new_sandbox_runs_remote_ug_then_is_deleted(fake, monkeypatch):
    interactive(monkeypatch, False)
    result = invoke("--profile", "test", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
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

    def timed_out(t, name):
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

    def timed_out(t, name):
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

    def interrupted_create(t, name):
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


@pytest.mark.parametrize(
    "argv",
    [
        ["resume", "claude"],
        ["resume"],
        ["--resume", "claude"],
    ],
    ids=["resume-command", "bare-resume", "deprecated-flag"],
)
def test_claude_resume_sends_only_the_saved_session_id(fake, monkeypatch, argv):
    """B1: a fresh --session-id alongside --resume is rejected by claude, so never add one."""
    interactive(monkeypatch)
    monkeypatch.setattr(cloud, "_warned_deprecations", set())
    target, session = _save_claude_pointer(fake)
    result = invoke("--profile", "test", "--directory", "/tmp/project", *argv)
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


def test_bare_cloud_honours_the_managed_default_agent(fake, monkeypatch):
    interactive(monkeypatch)
    _managed_default(monkeypatch, "codex")
    result = invoke("--profile", "test")
    assert result.exit_code == 0, result.output
    assert fake.created_names[0].startswith("ug-cloud-codex")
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


def test_cloud_resume_without_agent_picks_most_recent_conversation(fake, monkeypatch):
    interactive(monkeypatch)
    target = fake.target()
    cloud.atomic_write_json(
        cloud.session_path(target, "claude"),
        {"sandbox": "older", "opened_at": "2026-12-01T10:00:00+00:00"},
    )
    cloud.atomic_write_json(
        cloud.session_path(target, "codex"),
        {"sandbox": "newer", "opened_at": "2026-12-02T10:00:00+00:00"},
    )
    fake.rows = [{"name": "sandboxes/older"}, {"name": "sandboxes/newer"}]
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert fake.created_names == []
    assert "resume --last" in fake.session_argv[-1]


def test_cloud_resume_without_saved_conversation_explains_how_to_start(fake):
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 1
    assert "No previous cloud conversation" in result.output
    assert fake.created_names == []


def test_bare_resume_skips_a_pointer_whose_sandbox_is_gone(fake, monkeypatch):
    """N9: a stale pointer falls back to the other agent instead of failing the whole resume."""
    interactive(monkeypatch)
    target = fake.target()
    cloud.atomic_write_json(
        cloud.session_path(target, "claude"),
        {"sandbox": "gone", "opened_at": "2026-12-03T10:00:00+00:00"},
    )
    cloud.atomic_write_json(
        cloud.session_path(target, "codex"),
        {"sandbox": "existing", "opened_at": "2026-12-02T10:00:00+00:00"},
    )
    fake.rows = [{"name": "sandboxes/existing"}]
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 0, result.output
    assert "resume --last" in fake.session_argv[-1]
    assert not cloud.session_path(target, "claude").exists()


def test_bare_resume_with_only_stale_pointers_explains_how_to_start(fake, monkeypatch):
    interactive(monkeypatch)
    target = fake.target()
    cloud.atomic_write_json(
        cloud.session_path(target, "claude"),
        {"sandbox": "gone", "opened_at": "2026-12-03T10:00:00+00:00"},
    )
    fake.rows = []
    result = invoke("--profile", "test", "resume")
    assert result.exit_code == 1
    assert "No previous cloud conversation" in result.output
    assert not cloud.session_path(target, "claude").exists()


def test_resume_subcommand_forwards_remaining_arguments_to_the_agent(fake, monkeypatch):
    interactive(monkeypatch)
    target = fake.target()
    cloud.atomic_write_json(cloud.session_path(target, "codex"), {"sandbox": "existing"})
    fake.rows = [{"name": "sandboxes/existing"}]
    result = invoke("--profile", "test", "resume", "codex", "--model", "m")
    assert result.exit_code == 0, result.output
    assert "resume --last --model m" in fake.session_argv[-1]


# Deprecated spellings keep working with one warning.


def test_deprecated_sandbox_flag_selects_the_sandbox_with_a_warning(fake, monkeypatch):
    interactive(monkeypatch, False)
    monkeypatch.setattr(cloud, "_warned_deprecations", set())
    result = invoke("--profile", "test", "--sandbox", "existing", "claude", "-p", "hi")
    assert result.exit_code == 0, result.output
    assert "--sandbox is deprecated; use --id" in result.output
    assert fake.created_names == []
    assert fake.deleted == []


def test_sandbox_after_agent_name_goes_to_the_agent(fake, monkeypatch):
    interactive(monkeypatch, False)
    monkeypatch.setattr(cloud, "_warned_deprecations", set())
    result = invoke("--profile", "test", "codex", "--sandbox", "read-only", "exec", "hi")
    assert result.exit_code == 0, result.output
    assert "deprecated" not in result.output
    assert len(fake.created_names) == 1
    assert "--sandbox read-only exec hi" in fake.child_commands[-1]


def test_deprecated_resume_flag_still_resumes_with_a_warning(fake, monkeypatch):
    interactive(monkeypatch)
    monkeypatch.setattr(cloud, "_warned_deprecations", set())
    target = fake.target()
    cloud.atomic_write_json(cloud.session_path(target, "codex"), {"sandbox": "existing"})
    fake.rows = [{"name": "sandboxes/existing"}]
    result = invoke("--profile", "test", "--resume", "codex")
    assert result.exit_code == 0, result.output
    assert "use ug cloud resume codex" in result.output
    assert fake.created_names == []


def test_cloud_resume_is_not_silently_ignored_by_list(fake):
    result = invoke("--profile", "test", "--resume", "list")
    assert result.exit_code != 0
    assert "only supported with claude or codex" in result.output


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


def test_deprecated_ssh_command_opens_a_shell_with_a_warning(fake, monkeypatch):
    handoff = Mock()
    monkeypatch.setattr(cloud, "exec_or_spawn", handoff)
    monkeypatch.setattr(cloud, "_warned_deprecations", set())
    result = invoke("--profile", "test", "ssh", "test-sbx")
    assert result.exit_code == 0, result.output
    assert "use ug cloud shell" in result.output
    argv = handoff.call_args.args[0]
    assert argv[0] == SSH
    assert f"sandbox-agent@sandbox-{SANDBOX_ALIAS}" in " ".join(argv)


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
    assert fake.deleted == ["test-sbx"]


@pytest.mark.parametrize(
    "args",
    [
        ["--model", "exec"],
        ["--model", "example-model", "Explain exec"],
        ["--profile", "review", "Explain this code"],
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


def test_codex_fork_does_not_overwrite_saved_resume_pointer(fake, monkeypatch):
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
    assert "/usr/local/bin/ug" in script
    assert "python3" not in script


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
    assert payload == {
        "credential_available": True,
        "configured": False,
        "workspace": workspace,
        "profile": profile,
    }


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
        cloud.create_sandbox(t, "ug-cloud-claude-abcdef12")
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
        cloud.create_sandbox(t, "ug-cloud-claude-abcdef12")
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
    assert json.loads(cloud.create_sandbox(t, "ug-cloud-claude-abcdef12")) == {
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


def test_list_and_shell_stay_on_the_profile(monkeypatch, fake):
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


def test_every_command_warns_that_ug_cloud_is_experimental(fake, monkeypatch):
    handoff = Mock()
    monkeypatch.setattr(cloud, "exec_or_spawn", handoff)
    result = invoke("--profile", "test", "list")
    assert result.exit_code == 0, result.output
    # Rich boxes and wraps the warning to the terminal; compare the words, not the layout.
    text = " ".join(re.sub(r"\x1b\[[0-9;]*m|[│╭╮╰╯─]", " ", result.output).split())
    assert "EXPERIMENTAL" in text and "can change or break" in text


def test_experimental_warning_stays_off_stdout(capsys):
    cloud._experimental_warning()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "EXPERIMENTAL" in captured.err
