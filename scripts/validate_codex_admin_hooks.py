"""Offline Linux native-hook probe. Run only inside the documented disposable mount namespace."""

from __future__ import annotations

import argparse
import json
import os
import selectors
import shutil
import tempfile
import time
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--codex", type=Path, required=True)
    parser.add_argument("--databricks", type=Path, required=True)
    parser.add_argument("--probe", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    if os.geteuid() != 0 or not all(
        any(f" {path} " in line and " - tmpfs " in line for line in mounts)
        for path in ("/etc", "/opt")
    ):
        raise SystemExit("Refusing to run outside an isolated namespace with tmpfs /etc and /opt.")
    root = Path("/opt/ug-native")
    if not args.probe:
        shutil.copytree(args.runtime, root, symlinks=True)
        shutil.copy2(args.databricks, root / "bin/databricks")
        shutil.copy2(args.codex, root / "bin/codex")
        for path in (root, *root.rglob("*")):
            if not path.is_symlink():
                path.chmod(path.stat().st_mode & ~0o022)
        os.execv(
            str(root / "bin/python"),
            [
                str(root / "bin/python"),
                "-I",
                str(Path(__file__).absolute()),
                "--runtime",
                str(root),
                "--codex",
                str(root / "bin/codex"),
                "--databricks",
                str(root / "bin/databricks"),
                "--probe",
            ],
        )
    for mode in ("enabled", "off", "direct"):
        probe(args.codex, root, mode)


def probe(codex: Path, root: Path, mode: str) -> None:
    import subprocess

    from ucode import managed_files
    from ucode.constants import (
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
        ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    )
    from ucode.os_compatibility import subprocess_cross_os
    from ucode.smart_routing import codex_admin
    from ucode.smart_routing.orchestrator import DISABLED_CONTEXT
    from ucode.smart_routing.session_env import start_session

    os.environ["PATH"] = str(root / "bin")
    managed_files.set_machine_wide_only(True)
    codex_admin.provision()
    assert codex_admin.available()
    version = subprocess_cross_os.run(
        [str(codex), "--version"], capture_output=True, check=True, timeout=10, text=True
    ).stdout.strip()
    assert version == "codex-cli 0.171.0", version
    with tempfile.TemporaryDirectory(prefix="ug-admin-native-") as temporary:
        home = Path(temporary)
        (home / ".codex").mkdir()
        user_config = home / ".codex/config.toml"
        user_settings = (
            "[[hooks.SessionStart]]\n"
            '[[hooks.SessionStart.hooks]]\ntype = "command"\ncommand = "/bin/false"\n'
        )
        user_config.write_text(user_settings)
        env = {
            "HOME": str(home),
            "CODEX_HOME": str(home / ".codex"),
            "TMPDIR": os.environ["TMPDIR"],
            "PATH": str(root / "bin"),
            "SHELL": "/bin/sh",
            ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
            ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        }
        controls = start_session(env)
        if mode == "off":
            controls.write_text(json.dumps({ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0"}))
        env["OAUTH_TOKEN"] = ""
        diagnostics = (home / "codex.stderr").open("wb")
        proc = subprocess_cross_os.popen(
            [
                str(codex),
                "app-server",
                "-c",
                "features.hooks=true",
                "-c",
                'model_provider="offline"',
                "-c",
                'model_providers.offline={name="Offline",base_url="http://127.0.0.1:9/v1",wire_api="responses",request_max_retries=0,stream_max_retries=0}',
            ],
            env=env,
            cwd=home,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=diagnostics,
            text=False,
        )
        codex_admin.write_session(
            controls,
            {"workspace": "https://example.invalid"},
            ["system.ai.model"],
            proc.pid if mode != "direct" else os.getpid(),
        )
        messages = []
        buffer = b""
        selector = selectors.DefaultSelector()
        selector.register(proc.stdout, selectors.EVENT_READ)

        def send(method, params, request_id=None):
            message = {"method": method, "params": params}
            if request_id is not None:
                message["id"] = request_id
            proc.stdin.write(json.dumps(message).encode() + b"\n")
            proc.stdin.flush()

        def until(predicate):
            nonlocal buffer
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                for message in messages:
                    if predicate(message):
                        return message
                for key, _ in selector.select(timeout=0.5):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        raise AssertionError(
                            f"Codex exited: {proc.poll()}: "
                            f"{(home / 'codex.stderr').read_text()[-2000:]}"
                        )
                    buffer += chunk
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        messages.append(json.loads(line))
            raise AssertionError(f"Native hook probe timed out: {messages[-5:]}")

        try:
            send(
                "initialize",
                {
                    "clientInfo": {"name": "ug-admin-policy-probe", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
                1,
            )
            assert "result" in until(lambda m: m.get("id") == 1)
            send("initialized", {})
            send("hooks/list", {"cwds": [str(home)]}, 2)
            listed = until(lambda m: m.get("id") == 2)
            assert "result" in listed, listed
            entries = listed["result"]["data"][0]["hooks"]
            managed = [
                entry for entry in entries if entry["sourcePath"] == "/etc/codex/requirements.toml"
            ]
            assert len(managed) == 4, managed
            assert all(
                entry["isManaged"] and entry["enabled"] and entry["trustStatus"] == "managed"
                for entry in managed
            ), managed
            user = [entry for entry in entries if entry["sourcePath"] == str(user_config)]
            assert user and all(
                not entry["isManaged"] and entry["trustStatus"] == "untrusted" for entry in user
            ), user
            send("thread/start", {"cwd": str(home), "model": "offline"}, 3)
            thread = until(lambda m: m.get("id") == 3)
            assert "result" in thread, thread
            thread_id = thread["result"]["thread"]["id"]
            send(
                "turn/start",
                {
                    "threadId": thread_id,
                    "input": [{"type": "text", "text": "Inspect this task.", "text_elements": []}],
                },
                4,
            )
            completed = until(
                lambda m: (
                    m.get("method") == "hook/completed"
                    and m["params"]["run"]["eventName"] == "userPromptSubmit"
                )
            )
            run = completed["params"]["run"]
            assert run["status"] == "completed", run
            assert run["sourcePath"] == "/etc/codex/requirements.toml", run
            contexts = [entry["text"] for entry in run["entries"] if entry["kind"] == "context"]
            if mode == "enabled":
                assert contexts and all(DISABLED_CONTEXT not in text for text in contexts), run
            elif mode == "off":
                assert contexts and all(DISABLED_CONTEXT in text for text in contexts), run
            else:
                assert not run["entries"], run
            assert user_config.read_text() == user_settings
            assert not any(
                message.get("method") in ("hook/started", "hook/completed")
                and message["params"]["run"]["sourcePath"] == str(user_config)
                for message in messages
            )
            print(
                json.dumps(
                    {
                        "version": version,
                        "case": mode,
                        "managed_hooks": len(managed),
                        "user_hooks_still_untrusted": len(user),
                        "executed_source": run["sourcePath"],
                        "status": run["status"],
                        "context_entries": len(contexts),
                    }
                )
            )
        finally:
            diagnostics.close()
            selector.close()
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


if __name__ == "__main__":
    main()
