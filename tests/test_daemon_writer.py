"""Security and functional tests for the Stage 1 privileged writer daemon."""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

from ucode.daemon import peer_auth
from ucode.daemon.config import (
    DaemonConfig,
    DaemonConfigError,
    load_daemon_config,
    validate_workspace_url,
)
from ucode.daemon.identity import IdentityVerificationError, verify_user_token
from ucode.daemon.peer_auth import (
    PeerAuthError,
    PeerCredentials,
    verify_connected_server_peer,
    verify_server_socket_path,
)
from ucode.daemon.protocol import (
    MAX_MESSAGE_BYTES,
    MAX_TOKEN_BYTES,
    DaemonProtocolError,
    DaemonRequest,
    DaemonResponse,
    parse_request_bytes,
    read_bounded_line,
)
from ucode.daemon.server import WriterService, WriterUnixServer, scrub_runtime_environment
from ucode.daemon.writer_fs import (
    AllowlistedWriterFS,
    InstallIncompleteError,
    WriterFilesystemError,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Unix domain socket daemon tests require POSIX."
)


def _make_secure_root(tmp_path: Path) -> Path:
    root = tmp_path / "secure_root"
    root.mkdir(mode=0o755)
    return root


def _write_json(path: Path, data: dict, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o755)
    path.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(path, mode)


# ---------------------------------------------------------------------------
# Protocol hardening
# ---------------------------------------------------------------------------


class TestProtocolSecurity:
    def test_rejects_unknown_fields_on_refresh(self):
        raw = json.dumps(
            {
                "version": 1,
                "command": "refresh",
                "access_token": "tok_abc123",
                "workspace": "https://evil.example.com",
            }
        ).encode()
        with pytest.raises(DaemonProtocolError, match="Unexpected fields"):
            parse_request_bytes(raw)

    def test_rejects_path_or_config_injection(self):
        raw = json.dumps(
            {
                "version": 1,
                "command": "refresh",
                "access_token": "tok_abc123",
                "paths": ["/etc/passwd"],
            }
        ).encode()
        with pytest.raises(DaemonProtocolError, match="Unexpected fields"):
            parse_request_bytes(raw)

    def test_rejects_unknown_command(self):
        raw = json.dumps({"version": 1, "command": "exec_shell"}).encode()
        with pytest.raises(DaemonProtocolError, match="Unknown or missing"):
            parse_request_bytes(raw)

    @pytest.mark.parametrize("bad_token", ["", "tok\r\nX-Inject: 1", "tok with space", "tok\x00x"])
    def test_rejects_malformed_tokens(self, bad_token: str):
        raw = json.dumps({"version": 1, "command": "refresh", "access_token": bad_token}).encode()
        with pytest.raises(DaemonProtocolError):
            parse_request_bytes(raw)

    def test_rejects_oversized_token(self):
        raw = json.dumps(
            {"version": 1, "command": "refresh", "access_token": "a" * (MAX_TOKEN_BYTES + 1)}
        ).encode()
        with pytest.raises(DaemonProtocolError, match="maximum allowed length"):
            parse_request_bytes(raw)

    def test_rejects_oversized_frame(self):
        with pytest.raises(DaemonProtocolError, match="maximum allowed size"):
            parse_request_bytes(b"{" + b" " * MAX_MESSAGE_BYTES + b"}")

    def test_repr_never_leaks_token(self):
        secret = "dapi_super_secret_token_value_99999"
        req = DaemonRequest(command="refresh", access_token=secret)
        assert secret not in repr(req)
        assert "has_token=True" in repr(req)

    def test_read_bounded_line_caps_memory_on_streaming_attack(self):
        s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            payload = b"A" * (MAX_MESSAGE_BYTES + 2048) + b"\n"

            def _sender() -> None:
                try:
                    s2.sendall(payload)
                except OSError:
                    pass
                finally:
                    s2.close()

            t = threading.Thread(target=_sender)
            t.start()
            with pytest.raises(DaemonProtocolError, match="maximum allowed size"):
                read_bounded_line(s1)
            t.join(timeout=2)
        finally:
            s1.close()


# ---------------------------------------------------------------------------
# Config hardening
# ---------------------------------------------------------------------------


class TestConfigSecurity:
    def test_loads_valid_config(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        cfg_path = root / "etc" / "daemon.json"
        _write_json(
            cfg_path,
            {
                "workspace": "https://dbc-1234.cloud.databricks.com/",
                "agents": ["claude", "codex"],
                "expected_user": "Alice@Example.com",
                "bind_first_user": True,
                "refresh_interval_seconds": 3600,
            },
        )
        cfg = load_daemon_config(cfg_path, expected_owner_uid=os.getuid(), stop_at=root)
        assert cfg.workspace == "https://dbc-1234.cloud.databricks.com"
        assert cfg.agents == ("claude", "codex")
        assert cfg.expected_user == "alice@example.com"
        assert cfg.bind_first_user is True
        assert cfg.refresh_interval_seconds == 3600

    def test_rejects_symlinked_config(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        real_cfg = root / "etc" / "real.json"
        _write_json(real_cfg, {"workspace": "https://ws.example.com"})
        link_cfg = root / "etc" / "daemon.json"
        link_cfg.symlink_to(real_cfg)
        with pytest.raises(DaemonConfigError, match="symlink"):
            load_daemon_config(link_cfg, expected_owner_uid=os.getuid(), stop_at=root)

    def test_rejects_world_writable_parent(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        cfg_path = root / "etc" / "daemon.json"
        _write_json(cfg_path, {"workspace": "https://ws.example.com"})
        os.chmod(cfg_path.parent, 0o777)
        try:
            with pytest.raises(DaemonConfigError, match="writable by group or others"):
                load_daemon_config(cfg_path, expected_owner_uid=os.getuid(), stop_at=root)
        finally:
            os.chmod(cfg_path.parent, 0o755)

    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://ws.example.com",
            "https://user:pass@ws.example.com",
            "https://ws.example.com/extra/path",
            "https://ws.example.com?foo=bar",
            "not-a-url",
        ],
    )
    def test_rejects_unsafe_workspace_urls(self, tmp_path: Path, bad_url: str):
        root = _make_secure_root(tmp_path)
        cfg_path = root / "etc" / "daemon.json"
        _write_json(cfg_path, {"workspace": bad_url})
        with pytest.raises(DaemonConfigError):
            load_daemon_config(cfg_path, expected_owner_uid=os.getuid(), stop_at=root)

    def test_rejects_unknown_config_keys(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        cfg_path = root / "etc" / "daemon.json"
        _write_json(cfg_path, {"workspace": "https://ws.example.com", "shell_cmd": "id"})
        with pytest.raises(DaemonConfigError, match="Unknown keys"):
            load_daemon_config(cfg_path, expected_owner_uid=os.getuid(), stop_at=root)


# ---------------------------------------------------------------------------
# Filesystem allowlist, symlink, in-place ACL, and rollback tests
# ---------------------------------------------------------------------------


class TestWriterFSSecurity:
    def _make_fs(self, tmp_path: Path) -> tuple[Path, Path, Path, Path, AllowlistedWriterFS]:
        root = _make_secure_root(tmp_path)
        claude_dir = root / "ClaudeCode"
        codex_dir = root / "codex"
        prefs_dir = root / "ManagedPreferences"
        for d in (claude_dir, codex_dir, prefs_dir):
            d.mkdir(mode=0o755)
        claude_file = claude_dir / "managed-settings.json"
        codex_file = codex_dir / "requirements.toml"
        plist_file = prefs_dir / "com.anthropic.claudefordesktop.plist"
        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file, codex_file}),
            allowed_inplace_paths=frozenset({plist_file}),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        return root, claude_file, codex_file, plist_file, fs

    def test_rejects_non_allowlisted_path(self, tmp_path: Path):
        root, _, _, _, fs = self._make_fs(tmp_path)
        evil = root / "ClaudeCode" / "evil.json"
        with pytest.raises(WriterFilesystemError, match="allowlist"):
            fs.write_atomic(evil, b"{}")

    def test_rejects_symlink_at_target_on_atomic_write(self, tmp_path: Path):
        root, claude_file, _, _, fs = self._make_fs(tmp_path)
        victim = root / "victim.txt"
        victim.write_text("original", encoding="utf-8")
        claude_file.symlink_to(victim)
        with pytest.raises(WriterFilesystemError, match="symlink"):
            fs.write_atomic(claude_file, b'{"pwned": true}')
        assert victim.read_text(encoding="utf-8") == "original"

    def test_rejects_symlink_parent_directory(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        real_dir = root / "real"
        real_dir.mkdir(mode=0o755)
        link_dir = root / "link"
        link_dir.symlink_to(real_dir)
        target = link_dir / "managed-settings.json"
        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({target}),
            allowed_inplace_paths=frozenset(),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        with pytest.raises(WriterFilesystemError, match="symlink"):
            fs.write_atomic(target, b"{}")

    def test_inplace_write_preserves_inode_and_refuses_missing_file(self, tmp_path: Path):
        _, _, _, plist_file, fs = self._make_fs(tmp_path)
        with pytest.raises(WriterFilesystemError, match="missing"):
            fs.write_inplace(plist_file, b"<plist/>")

        plist_file.write_bytes(b"initial-plist")
        os.chmod(plist_file, 0o644)
        orig_inode = os.lstat(plist_file).st_ino

        fs.write_inplace(plist_file, b"updated-plist-content")
        assert os.lstat(plist_file).st_ino == orig_inode
        assert plist_file.read_bytes() == b"updated-plist-content"

    def test_inplace_write_refuses_symlink(self, tmp_path: Path):
        root, _, _, plist_file, fs = self._make_fs(tmp_path)
        victim = root / "victim.plist"
        victim.write_bytes(b"keep-me")
        plist_file.symlink_to(victim)
        with pytest.raises(WriterFilesystemError):
            fs.write_inplace(plist_file, b"overwritten")
        assert victim.read_bytes() == b"keep-me"

    def test_transaction_rolls_back_on_partial_failure(self, tmp_path: Path):
        _, claude_file, codex_file, plist_file, fs = self._make_fs(tmp_path)
        claude_file.write_text('{"v": 1}', encoding="utf-8")
        os.chmod(claude_file, 0o644)
        # plist_file is intentionally missing so the third write in the transaction fails.
        with pytest.raises(WriterFilesystemError):
            fs.apply_transaction(
                {
                    claude_file: '{"v": 2}',
                    codex_file: 'model_provider = "unity-gateway"\n',
                    plist_file: "<plist>new</plist>",
                }
            )
        # Both earlier mutations must be rolled back.
        assert claude_file.read_text(encoding="utf-8") == '{"v": 1}'
        assert not codex_file.exists()


# ---------------------------------------------------------------------------
# Identity verification hardening
# ---------------------------------------------------------------------------


class TestIdentityVerification:
    def test_accepts_active_human_user(self):
        user = verify_user_token(
            "https://ws.example.com",
            "user_tok",
            expected_user="alice@databricks.com",
            scim_fetcher=lambda ws, tok: {
                "id": "123",
                "active": True,
                "userName": "Alice@databricks.com",
                "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
            },
        )
        assert user.username == "alice@databricks.com"
        assert user.scim_id == "123"

    @pytest.mark.parametrize(
        "sp_payload",
        [
            {
                "userName": "sp@databricks.com",
                "applicationId": "11111111-2222-3333-4444-555555555555",
            },
            {
                "userName": "11111111-2222-3333-4444-555555555555",
                "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServicePrincipal"],
            },
            {
                "userName": "bot@databricks.com",
                "meta": {"resourceType": "ServicePrincipal"},
            },
            {"userName": "11111111-2222-3333-4444-555555555555"},
        ],
    )
    def test_rejects_service_principal_tokens(self, sp_payload: dict):
        with pytest.raises(IdentityVerificationError):
            verify_user_token(
                "https://ws.example.com",
                "sp_secret_tok",
                scim_fetcher=lambda ws, tok: sp_payload,
            )

    def test_rejects_inactive_user(self):
        with pytest.raises(IdentityVerificationError, match="inactive"):
            verify_user_token(
                "https://ws.example.com",
                "tok",
                scim_fetcher=lambda ws, tok: {"active": False, "userName": "alice@databricks.com"},
            )

    def test_rejects_expected_user_mismatch_without_leaking_token(self):
        secret = "tok_do_not_leak_12345"
        with pytest.raises(IdentityVerificationError, match="expected_user") as exc_info:
            verify_user_token(
                "https://ws.example.com",
                secret,
                expected_user="alice@databricks.com",
                scim_fetcher=lambda ws, tok: {"active": True, "userName": "bob@databricks.com"},
            )
        assert secret not in str(exc_info.value)


# ---------------------------------------------------------------------------
# Environment scrubbing & end-to-end Unix socket IPC tests
# ---------------------------------------------------------------------------


def test_scrub_runtime_environment():
    fake_env = {
        "DATABRICKS_BEARER": "leaked",
        "DATABRICKS_CLIENT_SECRET": "leaked",
        "PYTHONPATH": "/tmp/evil",
        "LD_PRELOAD": "/tmp/evil.so",
        "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
        "UG_SKIP_OS_SETTINGS": "1",
        "VIRTUAL_ENV": "/tmp/venv",
        "SAFE_KEEP_VAR": "ok",
    }

    scrub_runtime_environment(fake_env)

    for var in (
        "DATABRICKS_BEARER",
        "DATABRICKS_CLIENT_SECRET",
        "PYTHONPATH",
        "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES",
        "UG_SKIP_OS_SETTINGS",
        "VIRTUAL_ENV",
    ):
        assert var not in fake_env
    assert fake_env.get("SAFE_KEEP_VAR") == "ok"


def _send_ipc(sock_path: Path, raw: bytes) -> DaemonResponse:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5.0)
        conn.connect(str(sock_path))
        verify_connected_server_peer(conn, allowed_server_uids=frozenset({os.getuid()}))
        conn.sendall(raw)
        resp_bytes = read_bounded_line(conn)
        return DaemonResponse.from_wire_bytes(resp_bytes)


class TestUnixSocketServerEndToEnd:
    def test_full_refresh_watermark_bind_first_user_and_rate_limit(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        policy_dir = root / "policy"
        run_dir.mkdir(mode=0o755)
        policy_dir.mkdir(mode=0o755)

        sock_path = run_dir / "writer.sock"
        state_path = run_dir / "state.json"
        claude_file = policy_dir / "managed-settings.json"

        now_box = [100.0]
        plan_calls: list[str] = []

        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file}),
            allowed_inplace_paths=frozenset(),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            bind_first_user=True,
            socket_path=sock_path,
            state_path=state_path,
        )

        def fake_scim(_ws: str, tok: str) -> dict | None:
            if tok == "tok_alice":
                return {"active": True, "userName": "alice@databricks.com"}
            if tok == "tok_bob":
                return {"active": True, "userName": "bob@databricks.com"}
            return None

        def fake_fetch(_ws: str, _tok: str) -> dict:
            return {"update_time": "2026-12-07T00:00:00Z", "enabled_agents": {"claude": {}}}

        def fake_plan(_ws: str, raw: dict, _agents: list[str], _tok: str) -> dict[Path, str | None]:
            plan_calls.append(raw["update_time"])
            return {claude_file: json.dumps({"managed_by": "ugwriter", "t": raw["update_time"]})}

        service = WriterService(
            cfg,
            writer_fs=fs,
            scim_fetcher=fake_scim,
            config_fetcher=fake_fetch,
            plan_builder=fake_plan,
            min_refresh_gap_seconds=10.0,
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
            verify_server_socket_path(
                sock_path,
                expected_dir_owner_uid=os.getuid(),
                allowed_socket_owner_uids=frozenset({os.getuid()}),
                stop_at=root,
            )

            # 1. Initial status is signed_out.
            r0 = _send_ipc(sock_path, DaemonRequest(command="status").to_wire_bytes())
            assert r0.ok is True
            assert r0.status == "signed_out"

            # 2. First refresh applies managed file and binds alice.
            r1 = _send_ipc(
                sock_path,
                DaemonRequest(command="refresh", access_token="tok_alice").to_wire_bytes(),
            )
            assert r1.ok is True
            assert r1.status == "applied"
            assert r1.changed is True
            assert r1.user == "alice@databricks.com"
            assert json.loads(claude_file.read_text(encoding="utf-8"))["managed_by"] == "ugwriter"
            assert len(plan_calls) == 1

            # 3. Immediate second refresh hits per-UID rate limit.
            r_rl = _send_ipc(
                sock_path,
                DaemonRequest(command="refresh", access_token="tok_alice").to_wire_bytes(),
            )
            assert r_rl.ok is False
            assert r_rl.status == "rate_limited"

            # 4. After gap passes with same update_time, skips plan & rewrite.
            now_box[0] += 20.0
            r2 = _send_ipc(
                sock_path,
                DaemonRequest(command="refresh", access_token="tok_alice").to_wire_bytes(),
            )
            assert r2.ok is True
            assert r2.status == "unchanged"
            assert r2.changed is False
            assert len(plan_calls) == 1

            # 5. Another user is rejected because bind_first_user locked machine to alice.
            now_box[0] += 20.0
            r_bob = _send_ipc(
                sock_path, DaemonRequest(command="refresh", access_token="tok_bob").to_wire_bytes()
            )
            assert r_bob.ok is False
            assert r_bob.status == "unauthorized"
            assert "tok_bob" not in (r_bob.error or "")

            # 6. Malicious extra field rejected on wire.
            r_bad = _send_ipc(
                sock_path,
                b'{"version":1,"command":"refresh","access_token":"tok_alice","workspace":"https://evil"}\n',
            )
            assert r_bad.ok is False
            assert r_bad.status == "bad_request"
        finally:
            server.stop()
            thread.join(timeout=5)

    def test_client_rejects_wrong_server_uid(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        run_dir.mkdir(mode=0o755)
        sock_path = run_dir / "writer.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(1)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                cli.connect(str(sock_path))
                # Current test process UID is os.getuid(); require a different UID.
                wrong_uid = os.getuid() + 1
                with pytest.raises(PeerAuthError, match="unexpected daemon peer"):
                    verify_connected_server_peer(cli, allowed_server_uids=frozenset({wrong_uid}))
        finally:
            srv.close()

    def test_allowed_client_uids_blocks_disallowed_peer(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            socket_path=root / "w.sock",
            state_path=root / "s.json",
            allowed_client_uids=(99999,),
        )
        svc = WriterService(cfg)
        resp = svc.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=501))
        assert resp.ok is False
        assert resp.status == "forbidden"


# ---------------------------------------------------------------------------
# Audit hardening tests (Stage 1 audit findings H1-H4, M1-M8, L2-L5)
# ---------------------------------------------------------------------------


class TestAuditHardening:
    def test_read_bounded_line_enforces_total_slowloris_deadline(self):
        s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        stop = threading.Event()

        def _trickle() -> None:
            try:
                while not stop.is_set():
                    s2.sendall(b"a")
                    time.sleep(0.05)
            except OSError:
                pass
            finally:
                s2.close()

        t = threading.Thread(target=_trickle, daemon=True)
        t.start()
        try:
            with pytest.raises(TimeoutError):
                read_bounded_line(s1, total_timeout_seconds=0.2)
        finally:
            stop.set()
            s1.close()
            t.join(timeout=2)

    def test_read_bounded_line_exact_boundary(self):
        s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            payload = b"x" * MAX_MESSAGE_BYTES
            t = threading.Thread(target=lambda: (s2.sendall(payload + b"\n"), s2.close()))
            t.start()
            got = read_bounded_line(s1)
            t.join(timeout=2)
            assert len(got) == MAX_MESSAGE_BYTES
        finally:
            s1.close()

        s3, s4 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            oversized = b"x" * (MAX_MESSAGE_BYTES + 1)
            t = threading.Thread(target=lambda: (s4.sendall(oversized + b"\n"), s4.close()))
            t.start()
            with pytest.raises(DaemonProtocolError):
                read_bounded_line(s3)
            t.join(timeout=2)
        finally:
            s3.close()

    @pytest.mark.parametrize("bad_url", ["https://host:abc", "https://host:99999"])
    def test_bad_port_raises_daemon_config_error(self, bad_url: str):
        with pytest.raises(DaemonConfigError, match="invalid port"):
            validate_workspace_url(bad_url)

    def test_missing_policy_parent_returns_install_incomplete(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        missing_target = root / "does_not_exist" / "managed-settings.json"
        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({missing_target}),
            allowed_inplace_paths=frozenset(),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        with pytest.raises(InstallIncompleteError):
            fs.apply_transaction({missing_target: "{}"})

        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            socket_path=root / "w.sock",
            state_path=root / "s.json",
        )
        svc = WriterService(
            cfg,
            writer_fs=fs,
            scim_fetcher=lambda _ws, _tok: {"active": True, "userName": "alice@databricks.com"},
            config_fetcher=lambda _ws, _tok: {"update_time": "2026-12-07T00:00:00Z"},
            plan_builder=lambda _ws, _raw, _ag, _tok: {missing_target: "{}"},
        )
        resp = svc.handle_request(
            DaemonRequest(command="refresh", access_token="tok_alice"),
            PeerCredentials(uid=501),
        )
        assert resp.ok is False
        assert resp.status == "install_incomplete"

    def test_inplace_write_fault_after_truncate_rolls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        root = _make_secure_root(tmp_path)
        prefs_dir = root / "ManagedPreferences"
        prefs_dir.mkdir(mode=0o755)
        plist = prefs_dir / "com.anthropic.claudefordesktop.plist"
        plist.write_bytes(b"original-plist-bytes")
        os.chmod(plist, 0o644)

        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset(),
            allowed_inplace_paths=frozenset({plist}),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )

        real_write = os.write
        failed_once = [False]

        def flaky_write(fd: int, data: object) -> int:
            if not failed_once[0]:
                failed_once[0] = True
                raise OSError("simulated ENOSPC after ftruncate")
            return real_write(fd, data)  # type: ignore[arg-type]

        monkeypatch.setattr(os, "write", flaky_write)
        with pytest.raises(OSError, match="simulated ENOSPC"):
            fs.apply_transaction({plist: "new-plist-bytes"})

        assert plist.read_bytes() == b"original-plist-bytes"

    def test_sign_out_and_status_privacy_across_uids(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        policy_dir = root / "policy"
        policy_dir.mkdir(mode=0o755)
        target = policy_dir / "managed-settings.json"
        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({target}),
            allowed_inplace_paths=frozenset(),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            socket_path=root / "w.sock",
            state_path=root / "s.json",
        )
        svc = WriterService(
            cfg,
            writer_fs=fs,
            scim_fetcher=lambda _ws, _tok: {"active": True, "userName": "alice@databricks.com"},
            config_fetcher=lambda _ws, _tok: {"update_time": "2026-12-07T00:00:00Z"},
            plan_builder=lambda _ws, _raw, _ag, _tok: {target: "{}"},
            baseline_builder=lambda _ag: {target: '{"apiKeyHelper": "/usr/bin/false"}'},
        )
        r = svc.handle_request(
            DaemonRequest(command="refresh", access_token="tok_alice"),
            PeerCredentials(uid=501),
        )
        assert r.ok is True

        # Another local user cannot see alice's username in status or force sign_out.
        st_other = svc.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=502))
        assert st_other.ok is True
        assert st_other.user is None
        so_other = svc.handle_request(DaemonRequest(command="sign_out"), PeerCredentials(uid=502))
        assert so_other.ok is False
        assert so_other.status == "forbidden"

        # Active user sees their username and can sign out.
        st_self = svc.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=501))
        assert st_self.user == "alice@databricks.com"
        so_self = svc.handle_request(DaemonRequest(command="sign_out"), PeerCredentials(uid=501))
        assert so_self.ok is True

    def test_status_does_not_block_behind_slow_refresh(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        entered = threading.Event()
        release = threading.Event()

        def slow_scim(_ws: str, _tok: str) -> dict:
            entered.set()
            release.wait(timeout=5)
            return {"active": True, "userName": "alice@databricks.com"}

        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            socket_path=root / "w.sock",
            state_path=root / "s.json",
        )
        svc = WriterService(
            cfg,
            scim_fetcher=slow_scim,
            config_fetcher=lambda _ws, _tok: None,
        )
        t = threading.Thread(
            target=svc.handle_request,
            args=(DaemonRequest(command="refresh", access_token="tok"), PeerCredentials(uid=501)),
        )
        t.start()
        assert entered.wait(timeout=2)
        t0 = time.monotonic()
        st = svc.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=501))
        elapsed = time.monotonic() - t0
        release.set()
        t.join(timeout=2)
        assert st.ok is True
        assert elapsed < 0.5

    def test_sp_allowlist_rejects_emails_fallback_and_wrong_schema(self):
        # SP with UUID userName and an emails[] entry must be rejected.
        with pytest.raises(IdentityVerificationError):
            verify_user_token(
                "https://ws.example.com",
                "tok",
                scim_fetcher=lambda _ws, _tok: {
                    "active": True,
                    "userName": "11111111-2222-3333-4444-555555555555",
                    "emails": [{"value": "ops@databricks.com"}],
                },
            )
        # Payload with schemas list lacking core User schema must be rejected.
        with pytest.raises(IdentityVerificationError):
            verify_user_token(
                "https://ws.example.com",
                "tok",
                scim_fetcher=lambda _ws, _tok: {
                    "active": True,
                    "userName": "bot@databricks.com",
                    "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
                },
            )

    def test_per_uid_connection_cap_returns_busy(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        run_dir.mkdir(mode=0o755)
        sock_path = run_dir / "writer.sock"
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            socket_path=sock_path,
            state_path=run_dir / "state.json",
        )
        svc = WriterService(cfg)
        server = WriterUnixServer(
            svc,
            socket_dir_owner_uid=os.getuid(),
            stop_at=root,
            socket_mode=0o600,
            socket_timeout_seconds=1.0,
            max_concurrent_connections=4,
            max_active_per_uid=1,
        )
        server.bind()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            holder.connect(str(sock_path))
            # Give accept loop a moment to admit holder.
            time.sleep(0.1)
            resp = _send_ipc(sock_path, DaemonRequest(command="status").to_wire_bytes())
            assert resp.ok is False
            assert resp.status == "busy"
        finally:
            holder.close()
            server.stop()
            thread.join(timeout=5)

    def test_scrub_env_pins_path_and_strips_proxies_and_tls_overrides(self):
        env = {
            "PATH": "/Users/evil/bin:/usr/bin",
            "HOME": "/Users/evil",
            "http_proxy": "http://127.0.0.1:8080",
            "https_proxy": "http://127.0.0.1:8080",
            "SSL_CERT_FILE": "/tmp/evil.pem",
            "REQUESTS_CA_BUNDLE": "/tmp/evil.pem",
            "CODEX_HOME": "/tmp/evil_codex",
            "PYTHONOPTIMIZE": "1",
            "UCODE_DEBUG": "1",
        }
        scrub_runtime_environment(env)
        assert env == {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}

    def test_token_never_leaks_on_fetcher_or_planner_exception(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        secret = "tok_ultra_secret_never_leak"
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            socket_path=root / "w.sock",
            state_path=root / "s.json",
        )

        def boom_fetch(_ws: str, tok: str) -> dict:
            raise RuntimeError(f"upstream error with bearer {tok}")

        svc = WriterService(
            cfg,
            scim_fetcher=lambda _ws, _tok: {"active": True, "userName": "alice@databricks.com"},
            config_fetcher=boom_fetch,
        )
        resp = svc.handle_request(
            DaemonRequest(command="refresh", access_token=secret),
            PeerCredentials(uid=501),
        )
        assert resp.ok is False
        assert secret not in (resp.error or "")
        st = svc.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=501))
        assert secret not in (st.error or "")

    def test_darwin_xucred_binary_parsing(self, monkeypatch: pytest.MonkeyPatch):
        # 76-byte Darwin struct xucred: version=0, uid=501, ngroups=2, groups=[20, 80, ...]
        groups = [20, 80] + [0] * 14
        raw_xucred = struct.pack("=IIh2x16I", 0, 501, 2, *groups)
        raw_pid = struct.pack("i", 4242)

        class FakeDarwinSocket:
            def getsockopt(self, level: int, optname: int, buflen: int) -> bytes:
                if optname == peer_auth._LOCAL_PEERCRED:
                    assert buflen == len(raw_xucred)
                    return raw_xucred
                if optname == peer_auth._LOCAL_PEERPID:
                    return raw_pid
                raise OSError("unexpected opt")

        monkeypatch.setattr(peer_auth.sys, "platform", "darwin")
        creds = peer_auth.get_peer_credentials(FakeDarwinSocket())  # type: ignore[arg-type]
        assert creds == PeerCredentials(uid=501, gid=20, pid=4242)
