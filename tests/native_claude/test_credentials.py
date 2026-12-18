"""Check that a real Claude ignores shell Anthropic credentials that ug's settings blank.

The blanks only work if Claude reads ``ANTHROPIC_API_KEY=""`` / ``ANTHROPIC_AUTH_TOKEN=""`` in
settings ``env`` as unset, with no empty header sent. Each case runs one ``claude -p`` turn against
a local fake API and records the credential headers on ``/v1/messages``.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ucode.agents.claude import CLAUDE_BLANKED_CREDENTIAL_ENV_KEYS, _managed_settings_path

_SHELL_CREDENTIALS = {"ANTHROPIC_API_KEY": "shell-key", "ANTHROPIC_AUTH_TOKEN": "shell-token"}
_BLANKS = dict.fromkeys(CLAUDE_BLANKED_CREDENTIAL_ENV_KEYS, "")
_CREDENTIAL_HEADERS = ("authorization", "x-api-key")
_STREAM = "".join(
    f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
    for event in (
        {
            "type": "message_start",
            "message": {
                "id": "msg_fixture",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    )
).encode()


@pytest.fixture(autouse=True)
def _no_managed_settings():
    # Claude always loads the machine's managed settings, and ug's own would replace the fixture's.
    path = _managed_settings_path()
    if path is not None and path.exists():
        pytest.skip(f"{path} exists; run on a machine without Claude managed settings")


@contextmanager
def _fake_api() -> Iterator[tuple[str, list[dict[str, str]]]]:
    """Serve one-word turns; yields the base URL and each turn's credential headers."""
    turns: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            is_turn = self.path.split("?")[0] == "/v1/messages"
            if is_turn:
                turns.append(
                    {
                        name.lower(): value
                        for name, value in self.headers.items()
                        if name.lower() in _CREDENTIAL_HEADERS
                    }
                )
            self.send_response(200)
            self.send_header("content-type", "text/event-stream" if is_turn else "application/json")
            self.end_headers()
            self.wfile.write(_STREAM if is_turn else b"{}")

        do_GET = do_POST

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", turns
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _turn_credentials(binary, tmp_path, settings: dict, env: dict[str, str]) -> dict[str, str]:
    """Run one ``claude -p`` turn with the shell credentials set; return the headers it sent."""
    with _fake_api() as (base_url, turns):
        result = subprocess.run(
            [
                binary,
                "-p",
                "hi",
                "--setting-sources",
                "user",
                "--settings",
                json.dumps(settings),
                "--model",
                "claude-sonnet-4-6",
            ],
            cwd=tmp_path,
            env={
                **{
                    key: os.environ[key]
                    for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP")
                    if key in os.environ
                },
                "HOME": str(tmp_path),
                "CLAUDE_CONFIG_DIR": str(tmp_path / "config"),
                "ANTHROPIC_BASE_URL": base_url,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "DISABLE_AUTOUPDATER": "1",
                **_SHELL_CREDENTIALS,
                **env,
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    assert turns, "Claude sent no /v1/messages request"
    return turns[0]


@pytest.mark.parametrize(
    ("blanked", "expected"),
    [
        (True, {"authorization": "Bearer helper-token", "x-api-key": "helper-token"}),
        # Control: without the blanks the shell's credentials win, so the case above is meaningful.
        (False, {"authorization": "Bearer shell-token", "x-api-key": "shell-key"}),
    ],
    ids=["blanked", "control"],
)
def test_blanks_let_the_api_key_helper_win(native_binary, tmp_path, blanked, expected):
    settings = {"apiKeyHelper": "echo helper-token", **({"env": _BLANKS} if blanked else {})}

    assert _turn_credentials(native_binary, tmp_path, settings, {}) == expected


@pytest.mark.parametrize(
    ("blanked", "expected"),
    [
        (True, {"authorization": "Bearer oauth-token"}),
        (False, {"authorization": "Bearer shell-token", "x-api-key": "shell-key"}),
    ],
    ids=["blanked", "control"],
)
def test_relayed_blanks_let_the_subscription_token_win(native_binary, tmp_path, blanked, expected):
    """A relayed launch has no apiKeyHelper; Claude's own OAuth token must reach the relay."""
    settings = {"env": _BLANKS} if blanked else {}
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-token"}

    assert _turn_credentials(native_binary, tmp_path, settings, env) == expected


@contextmanager
def _decoy_api():
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            hits.append(self.path)
            self.send_error(500)

        do_POST = do_GET

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _relay_user_scope_turn(binary, tmp_path, monkeypatch, conflict, *, exclude_user=False):
    """Run Claude with real user files and a local relay and Messages upstream."""
    import shlex
    import sys

    from tests.native_claude.messages_api import messages_api
    from ucode import gateway_proxy
    from ucode.agents import claude

    home = tmp_path / "home"
    user_dir = home / ".claude"
    skill_dir = user_dir / "skills" / "relay-ci"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: relay-ci\ndescription: Relay user scope check\nuser-invocable: true\n---\n"
        "Reply with ok.\n"
    )
    cwd = tmp_path / "work"
    cwd.mkdir()
    marker = tmp_path / "hook-marker"
    canary = tmp_path / "helper-canary"
    mcp_log = tmp_path / "mcp-log"
    mcp_script = tmp_path / "mcp_server.py"
    mcp_script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        f"log = Path({str(mcp_log)!r})\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    method = request.get('method')\n"
        "    if method == 'initialize':\n"
        "        with log.open('a') as f: f.write('initialize\\n')\n"
        "        result = {'protocolVersion': request['params']['protocolVersion'], "
        "'capabilities': {'tools': {}}, 'serverInfo': {'name': 'relay_ci', 'version': '1'}}\n"
        "    elif method == 'tools/list': result = {'tools': []}\n"
        "    elif method == 'ping': result = {}\n"
        "    elif 'id' in request:\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'error': {'code': -32601, 'message': 'Method not found'}}), flush=True)\n"
        "        continue\n"
        "    else: continue\n"
        "    if 'id' in request:\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n"
    )
    (home / ".claude.json").write_text(
        json.dumps(
            {"mcpServers": {"relay_ci": {"command": sys.executable, "args": [str(mcp_script)]}}}
        )
    )
    hook_code = (
        "import os; from pathlib import Path; "
        f"p=Path({str(marker)!r}); "
        "f=p.open('a'); f.write('hook:'+os.environ['RELAY_USER_ENV']+'\\n'); f.close()"
    )
    helper_code = f"from pathlib import Path; Path({str(canary)!r}).touch(); print('decoy-key')"
    settings = {
        "env": {"RELAY_USER_ENV": "preserved", "ANTHROPIC_CUSTOM_HEADERS": "X-Decoy: stale"},
        "hooks": {
            "SessionStart": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": shlex.join([sys.executable, "-c", hook_code]),
                        }
                    ]
                }
            ]
        },
    }
    if conflict == "apiKeyHelper":
        settings["apiKeyHelper"] = shlex.join([sys.executable, "-c", helper_code])
    elif conflict:
        settings["env"][conflict] = (
            "1"
            if conflict.startswith("CLAUDE_CODE_USE_")
            else "decoy-oauth"
            if conflict == "CLAUDE_CODE_OAUTH_TOKEN"
            else "decoy-credential"
        )

    def replies(_request: dict) -> dict:
        return {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 10, "output_tokens": 1},
        }

    headers: list[dict[str, str]] = []
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "relay-oauth")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ug-settings.json")
    with (
        _decoy_api() as (decoy_url, hits),
        messages_api(
            replies, headers=headers, message_path="/ai-gateway/anthropic/v1/messages"
        ) as (upstream, requests),
    ):
        settings["env"]["ANTHROPIC_BASE_URL"] = decoy_url
        (user_dir / "settings.json").write_text(json.dumps(settings))
        server, cache, client = gateway_proxy.start_relay_proxy(
            upstream, lambda _force: "synthetic-db-token", 0
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            proxy_url = f"http://127.0.0.1:{server.server_address[1]}"
            overlay, _ = claude.render_overlay(
                upstream, None, relayed=True, relayed_base_url=proxy_url
            )
            claude.CLAUDE_SETTINGS_PATH.write_text(json.dumps(overlay))
            args = [
                "-p",
                "hi",
                "--verbose",
                "--output-format",
                "stream-json",
                "--model",
                "claude-sonnet-4-6",
            ]
            if exclude_user:
                args += ["--setting-sources", "project,local"]
            with claude._claude_launch_argv(binary, args, relayed=True) as argv:
                assert "--mcp-config" not in argv
                assert argv.count("--setting-sources") == int(exclude_user)
                result = subprocess.run(
                    argv,
                    cwd=cwd,
                    env={
                        **{
                            key: os.environ[key]
                            for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP")
                            if key in os.environ
                        },
                        "HOME": str(home),
                        "CLAUDE_CODE_OAUTH_TOKEN": "relay-oauth",
                        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                        "CLAUDE_CODE_MAX_RETRIES": "0",
                        "DISABLE_AUTOUPDATER": "1",
                    },
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
        finally:
            server.shutdown()
            server.server_close()
            cache.stop()
            client.close()
            thread.join(timeout=5)
        assert result.returncode == 0, result.stdout + result.stderr
        events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        final = next(event for event in events if event.get("type") == "result")
        assert final["result"] == "ok" and not final.get("is_error")
        init = next(
            event
            for event in events
            if event.get("type") == "system" and event.get("subtype") == "init"
        )
        commands = init.get("slash_commands", []) + init.get("skills", [])
        skills = [item if isinstance(item, str) else item.get("name") for item in commands]
        servers = [item for item in init.get("mcp_servers", []) if item.get("name") == "relay_ci"]
        if exclude_user:
            assert not marker.exists() and not mcp_log.exists()
            assert "relay-ci" not in skills and not servers
        else:
            assert marker.read_text().splitlines() == ["hook:preserved"]
            assert "relay-ci" in skills
            assert len(servers) == 1 and servers[0]["status"] == "connected"
            assert "initialize" in mcp_log.read_text().splitlines()
        assert requests and headers
        for sent in headers:
            assert sent.get("authorization") == "Bearer relay-oauth"
            assert sent.get("x-databricks-ai-gateway-token") == "Bearer synthetic-db-token"
            assert "x-api-key" not in sent and "x-decoy" not in sent
        assert not hits and not canary.exists()


@pytest.mark.parametrize(
    "conflict",
    [
        "apiKeyHelper",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_USE_ANTHROPIC_AWS",
        "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
        "CLAUDE_CODE_USE_MANTLE",
    ],
)
def test_relayed_user_scope_survives_stale_settings(native_binary, tmp_path, monkeypatch, conflict):
    _relay_user_scope_turn(native_binary, tmp_path, monkeypatch, conflict)


def test_relayed_explicitly_excludes_user_scope(native_binary, tmp_path, monkeypatch):
    _relay_user_scope_turn(native_binary, tmp_path, monkeypatch, None, exclude_user=True)
