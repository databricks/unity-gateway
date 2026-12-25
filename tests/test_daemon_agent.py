"""Security and end-to-end tests for Stage 2: DaemonClient and UserSignInAgent."""

from __future__ import annotations

import importlib
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from ucode import databricks
from ucode.daemon import agent as daemon_agent_mod
from ucode.daemon import client as daemon_client_mod
from ucode.daemon.agent import (
    UserSignInAgent,
    default_user_token_provider,
    scrub_user_auth_overrides,
)
from ucode.daemon.client import DaemonClient, resolve_default_server_uids
from ucode.daemon.config import DaemonConfig
from ucode.daemon.peer_auth import PeerAuthError
from ucode.daemon.protocol import DaemonProtocolError
from ucode.daemon.server import WriterService, WriterUnixServer
from ucode.daemon.writer_fs import AllowlistedWriterFS

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32", reason="Unix domain socket daemon tests require POSIX."
)


def _make_secure_root(tmp_path: Path) -> Path:
    root = tmp_path / "secure_root"
    root.mkdir(mode=0o755)
    return root


class TestCrossOSImportSafety:
    def test_daemon_modules_import_without_pwd_on_windows(self, monkeypatch: pytest.MonkeyPatch):
        """Simulates Windows where stdlib `pwd` is unavailable."""
        monkeypatch.setitem(sys.modules, "pwd", None)
        monkeypatch.setattr(daemon_client_mod.sys, "platform", "win32")
        importlib.reload(daemon_client_mod)
        assert resolve_default_server_uids() == frozenset({0})


def _preserve_databricks_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register ambient DATABRICKS_* keys on monkeypatch so scrubbing restores them at teardown."""
    for key, val in list(os.environ.items()):
        if key.startswith("DATABRICKS_"):
            monkeypatch.setenv(key, val)


class TestDefaultUserTokenProvider:
    def test_calls_real_profile_helper_without_metrics_bind(self, monkeypatch: pytest.MonkeyPatch):
        _preserve_databricks_env(monkeypatch)
        calls: list[dict[str, object]] = []
        bound: list[object] = []

        observed_env_during_fetch: list[dict[str, str]] = []

        def fake_get_for_profile(
            workspace: str,
            profile: str | None,
            *,
            force_refresh: bool,
            browser_login: bool,
            allow_reauth: bool,
            untimed: bool,
        ) -> str:
            observed_env_during_fetch.append(
                {k: v for k, v in os.environ.items() if k.startswith("DATABRICKS_")}
            )
            calls.append(
                {
                    "workspace": workspace,
                    "profile": profile,
                    "force_refresh": force_refresh,
                    "browser_login": browser_login,
                    "allow_reauth": allow_reauth,
                    "untimed": untimed,
                }
            )
            return "user_oauth_tok_123"

        monkeypatch.setattr(databricks, "_get_databricks_token_for_profile", fake_get_for_profile)
        monkeypatch.setattr(databricks.metrics, "bind", lambda *a, **kw: bound.append((a, kw)))
        monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "sp_secret")
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", "/tmp/evil_cfg")
        monkeypatch.setenv("DATABRICKS_AZURE_CLIENT_SECRET", "az_secret")

        tok_silent = default_user_token_provider("https://ws.example.com", False)
        assert tok_silent == "user_oauth_tok_123"
        assert calls[-1] == {
            "workspace": "https://ws.example.com",
            "profile": None,
            "force_refresh": False,
            "browser_login": False,
            "allow_reauth": False,
            "untimed": True,
        }
        assert bound == []
        # All DATABRICKS_* env vars were scrubbed during the token fetch...
        assert observed_env_during_fetch[-1] == {}
        # ...and cleanly restored afterwards so in-process callers keep their environment.
        assert os.environ.get("DATABRICKS_CLIENT_SECRET") == "sp_secret"
        assert os.environ.get("DATABRICKS_CONFIG_FILE") == "/tmp/evil_cfg"
        assert os.environ.get("DATABRICKS_AZURE_CLIENT_SECRET") == "az_secret"

        tok_interactive = default_user_token_provider("https://ws.example.com", True)
        assert tok_interactive == "user_oauth_tok_123"
        assert calls[-1]["browser_login"] is True
        assert calls[-1]["allow_reauth"] is True


@_POSIX_ONLY
class TestClientSocketSquatDefense:
    def test_send_transmits_zero_bytes_when_server_peer_uid_mismatches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Exercises DaemonClient.send() directly past socket-path check to verify zero bytes sent."""
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        run_dir.mkdir(mode=0o755)
        sock_path = run_dir / "writer.sock"

        received: list[bytes] = []
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(1)
        srv.settimeout(2.0)

        def _rogue_server() -> None:
            try:
                conn, _ = srv.accept()
                conn.settimeout(0.5)
                try:
                    received.append(conn.recv(4096))
                except OSError:
                    pass
                finally:
                    conn.close()
            except OSError:
                pass
            finally:
                srv.close()

        t = threading.Thread(target=_rogue_server, daemon=True)
        t.start()

        # Bypass only the pre-connect lstat owner check so we specifically test
        # verify_connected_server_peer inside DaemonClient.send().
        monkeypatch.setattr(daemon_client_mod, "verify_server_socket_path", lambda *a, **kw: None)
        client = DaemonClient(
            sock_path,
            allowed_server_uids=frozenset({os.getuid() + 1}),
            expected_dir_owner_uid=os.getuid(),
            stop_at=root,
        )
        with pytest.raises(PeerAuthError, match="unexpected daemon peer"):
            client.refresh("tok_must_never_reach_rogue_server")
        t.join(timeout=2)
        assert received in ([], [b""])

    def test_refuses_untrusted_socket_owner_before_connect(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        run_dir.mkdir(mode=0o755)
        sock_path = run_dir / "writer.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(1)
        try:
            client = DaemonClient(
                sock_path,
                allowed_server_uids=frozenset({os.getuid() + 1}),
                expected_dir_owner_uid=os.getuid(),
                stop_at=root,
            )
            with pytest.raises(PeerAuthError, match="Untrusted daemon socket owner"):
                client.refresh("tok_secret")
        finally:
            srv.close()

    def test_refuses_symlinked_socket(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        run_dir.mkdir(mode=0o755)
        real_sock = run_dir / "real.sock"
        link_sock = run_dir / "writer.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(real_sock))
        link_sock.symlink_to(real_sock)
        try:
            client = DaemonClient(
                link_sock,
                allowed_server_uids=frozenset({os.getuid()}),
                expected_dir_owner_uid=os.getuid(),
                stop_at=root,
            )
            with pytest.raises(PeerAuthError, match="symlink"):
                client.refresh("tok_secret")
        finally:
            srv.close()

    def test_refuses_world_writable_socket_dir(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        run_dir.mkdir(mode=0o777)
        os.chmod(run_dir, 0o777)
        sock_path = run_dir / "writer.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        try:
            client = DaemonClient(
                sock_path,
                allowed_server_uids=frozenset({os.getuid()}),
                expected_dir_owner_uid=os.getuid(),
                stop_at=root,
            )
            with pytest.raises(PeerAuthError, match="Untrusted daemon socket directory"):
                client.refresh("tok_secret")
        finally:
            os.chmod(run_dir, 0o755)
            srv.close()

    def test_client_enforces_single_total_timeout_on_hanging_server(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        run_dir.mkdir(mode=0o755)
        sock_path = run_dir / "writer.sock"
        done = threading.Event()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(1)

        def _hang() -> None:
            conn, _ = srv.accept()
            done.wait(timeout=3)
            conn.close()
            srv.close()

        t = threading.Thread(target=_hang, daemon=True)
        t.start()
        try:
            client = DaemonClient(
                sock_path,
                allowed_server_uids=frozenset({os.getuid()}),
                expected_dir_owner_uid=os.getuid(),
                stop_at=root,
                timeout_seconds=0.25,
            )
            t0 = time.monotonic()
            with pytest.raises(TimeoutError):
                client.status()
            assert (time.monotonic() - t0) < 1.0
        finally:
            done.set()
            t.join(timeout=2)

    def test_client_rejects_malformed_response(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        run_dir.mkdir(mode=0o755)
        sock_path = run_dir / "writer.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(1)

        def _garbage() -> None:
            conn, _ = srv.accept()
            conn.recv(4096)
            conn.sendall(b"not-json\n")
            conn.close()
            srv.close()

        t = threading.Thread(target=_garbage, daemon=True)
        t.start()
        client = DaemonClient(
            sock_path,
            allowed_server_uids=frozenset({os.getuid()}),
            expected_dir_owner_uid=os.getuid(),
            stop_at=root,
        )
        with pytest.raises(DaemonProtocolError):
            client.status()
        t.join(timeout=2)


@_POSIX_ONLY
class TestUserSignInAgentEndToEnd:
    def test_scrub_user_auth_overrides_clears_all_databricks_vars(self):
        env = {
            "DATABRICKS_BEARER": "sp_bearer",
            "DATABRICKS_BEARER_COMMAND": "/bin/evil",
            "DATABRICKS_TOKEN": "dapi_pat",
            "DATABRICKS_CLIENT_ID": "sp_id",
            "DATABRICKS_CLIENT_SECRET": "sp_secret",
            "DATABRICKS_AUTH_TYPE": "oauth-m2m",
            "DATABRICKS_CONFIG_PROFILE": "ci-sp",
            "DATABRICKS_CONFIG_FILE": "/tmp/evil",
            "DATABRICKS_AZURE_CLIENT_SECRET": "az_secret",
            "HOME": "/Users/alice",
        }
        scrub_user_auth_overrides(env)
        assert env == {"HOME": "/Users/alice"}

    def test_main_refuses_to_run_as_writer_uid(self, monkeypatch: pytest.MonkeyPatch):
        _preserve_databricks_env(monkeypatch)
        monkeypatch.setattr(
            daemon_agent_mod, "resolve_default_server_uids", lambda: frozenset({0, 499})
        )
        monkeypatch.setattr(os, "geteuid", lambda: 499)
        assert daemon_agent_mod.main(["--status"]) == 2

    def test_agent_login_refresh_watermark_and_run_loop_reprompt_cooldown(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        policy_dir = root / "policy"
        run_dir.mkdir(mode=0o755)
        policy_dir.mkdir(mode=0o755)

        sock_path = run_dir / "writer.sock"
        state_path = run_dir / "writer-state.json"
        claude_file = policy_dir / "managed-settings.json"

        now_box = [1000.0]
        cached_token: list[str | None] = [None]
        interactive_prompts: list[int] = []

        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file}),
            allowed_inplace_paths=frozenset(),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            socket_path=sock_path,
            state_path=state_path,
            refresh_interval_seconds=3600,
        )
        service = WriterService(
            cfg,
            writer_fs=fs,
            scim_fetcher=lambda _ws, tok: (
                {"active": True, "userName": "alice@databricks.com"} if tok == "tok_alice" else None
            ),
            config_fetcher=lambda _ws, _tok: {
                "update_time": "2026-12-07T01:00:00Z",
                "enabled_agents": {"claude": {}},
            },
            plan_builder=lambda _ws, raw, _agents, _tok: {
                claude_file: json.dumps({"ok": True, "u": raw["update_time"]})
            },
            min_refresh_gap_seconds=5.0,
            clock=lambda: now_box[0],
        )
        server = WriterUnixServer(
            service,
            socket_dir_owner_uid=os.getuid(),
            stop_at=root,
            socket_mode=0o600,
        )
        server.bind()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = DaemonClient(
                sock_path,
                allowed_server_uids=frozenset({os.getuid()}),
                expected_dir_owner_uid=os.getuid(),
                stop_at=root,
            )

            def fake_token_provider(_ws: str, allow_interactive: bool) -> str | None:
                if not allow_interactive:
                    return cached_token[0]
                interactive_prompts.append(1)
                return cached_token[0]

            agent = UserSignInAgent(
                cfg.workspace,
                client,
                token_provider=fake_token_provider,
                interactive_cooldown_seconds=900.0,
                clock=lambda: now_box[0],
            )

            # 1. No cached token + user declines login -> prompts once, returns auth_required.
            o1 = agent.sync_once(allow_interactive=True)
            assert o1.ok is False
            assert o1.status == "auth_required"
            assert o1.prompted_login is True
            assert len(interactive_prompts) == 1

            # 2. Immediate retry respects cooldown (no second browser prompt).
            now_box[0] += 60.0
            o2 = agent.sync_once(allow_interactive=True)
            assert o2.ok is False
            assert o2.prompted_login is False
            assert len(interactive_prompts) == 1

            # 3. After cooldown elapses (e.g. token expired later), re-prompts once.
            now_box[0] += 900.0
            o2b = agent.sync_once(allow_interactive=True)
            assert o2b.prompted_login is True
            assert len(interactive_prompts) == 2

            # 4. After user signs in (token appears in cache), silent sync succeeds with no prompt.
            cached_token[0] = "tok_alice"
            now_box[0] += 60.0
            o3 = agent.sync_once(allow_interactive=False)
            assert o3.ok is True
            assert o3.status == "applied"
            assert o3.changed is True
            assert o3.prompted_login is False
            assert json.loads(claude_file.read_text(encoding="utf-8"))["ok"] is True

            # 5. Next silent sync hits unchanged watermark.
            now_box[0] += 60.0
            o4 = agent.sync_once(allow_interactive=False)
            assert o4.ok is True
            assert o4.status == "unchanged"
            assert o4.changed is False

            # 6. Daemon status reflects signed-in user.
            st = client.status()
            assert st.ok is True
            assert st.status == "ready"
            assert st.user == "alice@databricks.com"
        finally:
            server.stop()
            thread.join(timeout=5)

    def test_cli_status_json_sign_in_and_sign_out_flags(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        """Exercises the exact CLI flags the macOS menu bar helper invokes."""
        _preserve_databricks_env(monkeypatch)
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        policy_dir = root / "policy"
        run_dir.mkdir(mode=0o755)
        policy_dir.mkdir(mode=0o755)

        sock_path = run_dir / "writer.sock"
        state_path = run_dir / "writer-state.json"
        cfg_path = root / "daemon.json"
        claude_file = policy_dir / "managed-settings.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "workspace": "https://ws.example.com",
                    "agents": ["claude"],
                    "socket_path": str(sock_path),
                    "state_path": str(state_path),
                    "session_ttl_seconds": 3600,
                }
            ),
            encoding="utf-8",
        )
        os.chmod(cfg_path, 0o644)

        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file}),
            allowed_inplace_paths=frozenset(),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            socket_path=sock_path,
            state_path=state_path,
            session_ttl_seconds=3600,
        )
        svc = WriterService(
            cfg,
            writer_fs=fs,
            scim_fetcher=lambda _ws, _tok: {"active": True, "userName": "alice@databricks.com"},
            config_fetcher=lambda _ws, _tok: {
                "update_time": "2026-12-07T00:00:00Z",
                "enabled_agents": {"claude": {}},
            },
            plan_builder=lambda _ws, _raw, _ag, _tok: {claude_file: '{"ok": true}'},
            baseline_builder=lambda _ag: {claude_file: '{"apiKeyHelper": "/usr/bin/false"}'},
            min_refresh_gap_seconds=0.0,
        )
        server = WriterUnixServer(
            svc, socket_dir_owner_uid=os.getuid(), stop_at=root, socket_mode=0o600
        )
        server.bind()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # Make agent.main use our test UID/root for config and client peer verification.
            monkeypatch.setattr(
                daemon_agent_mod,
                "load_daemon_config",
                lambda p: daemon_agent_mod.DaemonConfig(
                    workspace="https://ws.example.com",
                    agents=("claude",),
                    socket_path=sock_path,
                    state_path=state_path,
                    session_ttl_seconds=3600,
                ),
            )
            monkeypatch.setattr(
                daemon_agent_mod,
                "DaemonClient",
                lambda path=sock_path, **_kw: DaemonClient(
                    path,
                    allowed_server_uids=frozenset({os.getuid()}),
                    expected_dir_owner_uid=os.getuid(),
                    stop_at=root,
                ),
            )
            monkeypatch.setattr(
                daemon_agent_mod, "resolve_default_server_uids", lambda: frozenset({0})
            )
            if os.getuid() == 0:
                pytest.skip("test expects non-root uid")

            monkeypatch.setattr(
                databricks,
                "_get_databricks_token_for_profile",
                lambda *a, **kw: "tok_a",
            )

            # 1. --status-json returns signed_out JSON
            assert daemon_agent_mod.main(["--config", str(cfg_path), "--status-json"]) == 0
            st0 = json.loads(capsys.readouterr().out)
            assert st0["ok"] is True
            assert st0["status"] == "signed_out"

            # 2. --sign-in configures system via daemon
            assert daemon_agent_mod.main(["--config", str(cfg_path), "--sign-in"]) == 0
            capsys.readouterr()
            assert json.loads(claude_file.read_text(encoding="utf-8")) == {"ok": True}

            # 3. --status-json now returns ready with user and expires_at
            assert daemon_agent_mod.main(["--config", str(cfg_path), "--status-json"]) == 0
            st1 = json.loads(capsys.readouterr().out)
            assert st1["status"] == "ready"
            assert st1["user"] == "alice@databricks.com"
            assert st1["expires_at"] is not None

            # 4. --sign-out clears session and restores deny baseline
            assert daemon_agent_mod.main(["--config", str(cfg_path), "--sign-out"]) == 0
            assert json.loads(claude_file.read_text(encoding="utf-8")) == {
                "apiKeyHelper": "/usr/bin/false"
            }
        finally:
            server.stop()
            thread.join(timeout=5)
