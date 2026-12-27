"""Security and end-to-end tests for Stage 4: lazy CLI/Desktop gating and TTL expiry."""

from __future__ import annotations

import json
import os
import plistlib
import sys
import threading
from pathlib import Path

import pytest

from ucode.daemon.client import DaemonClient
from ucode.daemon.config import (
    DaemonConfig,
    DaemonConfigError,
    validate_bundle_id,
    validate_session_ttl,
)
from ucode.daemon.desktop_gate import DesktopLaunchGate, RunningDesktopApp
from ucode.daemon.gate import (
    DaemonGateError,
    ensure_daemon_ready_for_cli_launch,
    ensure_daemon_session,
)
from ucode.daemon.peer_auth import PeerCredentials
from ucode.daemon.protocol import DaemonRequest
from ucode.daemon.server import WriterService, WriterUnixServer
from ucode.daemon.writer_fs import AllowlistedWriterFS

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Unix domain socket daemon tests require POSIX."
)


def _make_secure_root(tmp_path: Path) -> Path:
    root = tmp_path / "secure_root"
    root.mkdir(mode=0o755)
    return root


class TestSessionTTLExpiryAndBaselineInvalidation:
    @pytest.mark.parametrize("bad_ttl", [-1, 30, 59, 31 * 86_400, True])
    def test_validate_session_ttl_rejects_out_of_range(self, bad_ttl: object):
        with pytest.raises(DaemonConfigError):
            validate_session_ttl(bad_ttl)

    @pytest.mark.parametrize("good_ttl", [0, 60, 300, 86_400, 30 * 86_400])
    def test_validate_session_ttl_accepts_valid(self, good_ttl: int):
        assert validate_session_ttl(good_ttl) == good_ttl

    @pytest.mark.parametrize(
        "bad_bid",
        ['com.foo"; do shell script "id', "../evil", "", "has space"],
    )
    def test_validate_bundle_id_rejects_applescript_injection(self, bad_bid: str):
        with pytest.raises(DaemonConfigError):
            validate_bundle_id(bad_bid)

    def test_expiry_restores_deny_baselines_preserves_bound_user_and_forces_resync(
        self, tmp_path: Path
    ):
        root = _make_secure_root(tmp_path)
        policy_dir = root / "policy"
        prefs_dir = root / "ManagedPreferences"
        policy_dir.mkdir(mode=0o755)
        prefs_dir.mkdir(mode=0o755)

        claude_file = policy_dir / "managed-settings.json"
        codex_file = policy_dir / "requirements.toml"
        desktop_plist = prefs_dir / "com.anthropic.claudefordesktop.plist"
        initial_plist = plistlib.dumps(
            {
                "deploymentMode": "3p",
                "inferenceProvider": "gateway",
                "inferenceGatewayBaseUrl": "https://prelogin.invalid",
            },
            fmt=plistlib.FMT_XML,
        )
        desktop_plist.write_bytes(initial_plist)
        os.chmod(desktop_plist, 0o644)
        orig_plist_inode = os.lstat(desktop_plist).st_ino

        mono_now = [100.0]
        wall_now = [1_700_000_000.0]
        plan_calls: list[int] = []

        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file, codex_file}),
            allowed_inplace_paths=frozenset({desktop_plist}),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude", "codex"),
            bind_first_user=True,
            session_ttl_seconds=300,
            socket_path=root / "w.sock",
            state_path=root / "state.json",
            desktop_plist_path=desktop_plist,
        )

        def fake_plan(
            _ws: str, _raw: dict, _agents: list[str], _tok: str
        ) -> dict[Path, str | None]:
            plan_calls.append(1)
            real_plist = plistlib.dumps(
                {
                    "deploymentMode": "3p",
                    "inferenceProvider": "gateway",
                    "inferenceGatewayBaseUrl": "https://ws.example.com/ai-gateway/anthropic",
                },
                fmt=plistlib.FMT_XML,
            ).decode("utf-8")
            return {
                claude_file: json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://ws.example.com"}}),
                codex_file: 'base_url = "https://ws.example.com/ai-gateway/openai"\n',
                desktop_plist: real_plist,
            }

        def fake_baselines(_agents: list[str]) -> dict[Path, str | None]:
            deny_plist = plistlib.dumps(
                {
                    "deploymentMode": "3p",
                    "inferenceProvider": "gateway",
                    "inferenceGatewayBaseUrl": "https://prelogin.invalid",
                },
                fmt=plistlib.FMT_XML,
            ).decode("utf-8")
            return {
                claude_file: json.dumps({"allowedProviders": []}),
                codex_file: 'base_url = "https://prelogin.invalid"\n',
                desktop_plist: deny_plist,
            }

        svc = WriterService(
            cfg,
            writer_fs=fs,
            scim_fetcher=lambda _ws, tok: (
                {"active": True, "userName": "alice@databricks.com"}
                if tok == "tok_alice"
                else {"active": True, "userName": "bob@databricks.com"}
            ),
            config_fetcher=lambda _ws, _tok: {
                "update_time": "2026-12-07T00:00:00Z",
                "enabled_agents": {"claude": {}, "codex": {}},
            },
            plan_builder=fake_plan,
            baseline_builder=fake_baselines,
            min_refresh_gap_seconds=5.0,
            clock=lambda: mono_now[0],
            wall_clock=lambda: wall_now[0],
        )

        # 1. Initial sign-in & refresh succeeds and sets expires_at.
        r1 = svc.handle_request(
            DaemonRequest(command="refresh", access_token="tok_alice"),
            PeerCredentials(uid=501),
        )
        assert r1.ok is True
        assert r1.status == "applied"
        assert r1.expires_at is not None
        assert r1.expired is False
        assert os.lstat(desktop_plist).st_ino == orig_plist_inode
        assert (
            plistlib.loads(desktop_plist.read_bytes())["inferenceGatewayBaseUrl"]
            == "https://ws.example.com/ai-gateway/anthropic"
        )

        # 2. Before TTL passes, status is ready.
        wall_now[0] += 200.0
        st_before = svc.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=501))
        assert st_before.status == "ready"
        assert st_before.expired is False

        # 3. After TTL passes, status transitions to expired and restores pre-login deny baselines!
        wall_now[0] += 150.0
        st_after = svc.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=501))
        assert st_after.ok is True
        assert st_after.status == "expired"
        assert st_after.expired is True
        assert json.loads(claude_file.read_text(encoding="utf-8")) == {"allowedProviders": []}
        assert "https://prelogin.invalid" in codex_file.read_text(encoding="utf-8")
        assert (
            plistlib.loads(desktop_plist.read_bytes())["inferenceGatewayBaseUrl"]
            == "https://prelogin.invalid"
        )
        assert os.lstat(desktop_plist).st_ino == orig_plist_inode

        # 4. bound_user is still enforced after expiry (bob cannot hijack machine).
        mono_now[0] += 10.0
        r_bob = svc.handle_request(
            DaemonRequest(command="refresh", access_token="tok_bob"),
            PeerCredentials(uid=501),
        )
        assert r_bob.ok is False
        assert r_bob.status == "unauthorized"

        # 5. Alice re-authenticates -> bypasses unchanged watermark and restores real configs!
        mono_now[0] += 10.0
        r2 = svc.handle_request(
            DaemonRequest(command="refresh", access_token="tok_alice"),
            PeerCredentials(uid=501),
        )
        assert r2.ok is True
        assert r2.status == "applied"
        assert len(plan_calls) == 2
        assert (
            plistlib.loads(desktop_plist.read_bytes())["inferenceGatewayBaseUrl"]
            == "https://ws.example.com/ai-gateway/anthropic"
        )


class TestLazyCLIGate:
    def test_unmanaged_machine_is_noop(self, tmp_path: Path):
        res = ensure_daemon_ready_for_cli_launch("claude", config_path=tmp_path / "missing.json")
        assert res.managed is False
        assert res.refreshed is False

    def test_tampered_config_fails_closed(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        victim = root / "real.json"
        victim.write_text('{"workspace": "https://ws.example.com"}', encoding="utf-8")
        link = root / "daemon.json"
        link.symlink_to(victim)
        with pytest.raises(DaemonGateError, match="invalid"):
            ensure_daemon_ready_for_cli_launch(
                "claude",
                config_path=link,
                expected_owner_uid=os.getuid(),
                stop_at=root,
            )

    def test_cli_gate_lazy_login_then_ready_then_forced_relogin_on_expiry(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        policy_dir = root / "policy"
        run_dir.mkdir(mode=0o755)
        policy_dir.mkdir(mode=0o755)

        sock_path = run_dir / "writer.sock"
        state_path = run_dir / "writer-state.json"
        claude_file = policy_dir / "managed-settings.json"
        mono_now = [100.0]
        wall_now = [1_700_000_000.0]

        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file}),
            allowed_inplace_paths=frozenset(),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude", "codex"),
            session_ttl_seconds=120,
            socket_path=sock_path,
            state_path=state_path,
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
            baseline_builder=lambda _ag: {claude_file: '{"allowedProviders": []}'},
            min_refresh_gap_seconds=1.0,
            clock=lambda: mono_now[0],
            wall_clock=lambda: wall_now[0],
        )
        server = WriterUnixServer(
            svc,
            socket_dir_owner_uid=os.getuid(),
            stop_at=root,
            socket_mode=0o600,
        )
        server.bind()
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            client = DaemonClient(
                sock_path,
                allowed_server_uids=frozenset({os.getuid()}),
                expected_dir_owner_uid=os.getuid(),
                stop_at=root,
            )
            interactive_calls: list[bool] = []
            force_login_calls: list[str] = []
            cached: list[str | None] = [None]

            def fake_token_provider(_ws: str, allow_interactive: bool) -> str | None:
                if allow_interactive:
                    interactive_calls.append(True)
                    cached[0] = "tok_alice"
                return cached[0]

            def fake_force_login(ws: str) -> None:
                force_login_calls.append(ws)
                cached[0] = "tok_alice_reauthed"

            # 1. First CLI launch triggers interactive login + elevated refresh.
            g1 = ensure_daemon_session(
                cfg,
                target_label="claude",
                client=client,
                token_provider=fake_token_provider,
                force_login_fn=fake_force_login,
                status_printer=lambda _m: None,
            )
            assert g1.refreshed is True
            assert len(interactive_calls) == 1
            assert len(force_login_calls) == 0

            # 2. Second CLI launch within TTL proceeds immediately with zero prompts.
            g2 = ensure_daemon_session(
                cfg,
                target_label="claude",
                client=client,
                token_provider=fake_token_provider,
                force_login_fn=fake_force_login,
                status_printer=lambda _m: None,
            )
            assert g2.refreshed is False
            assert g2.status == "ready"
            assert len(interactive_calls) == 1

            # 2b. Manual menu-bar Refresh Config Now (refresh_if_ready=True) refreshes silently
            #     without prompting browser login or printing a sign-in banner.
            mono_now[0] += 10.0
            printed: list[str] = []
            g2b = ensure_daemon_session(
                cfg,
                target_label="Unity Gateway",
                client=client,
                token_provider=fake_token_provider,
                force_login_fn=fake_force_login,
                status_printer=printed.append,
                refresh_if_ready=True,
            )
            assert g2b.refreshed is True
            assert printed == []
            assert len(interactive_calls) == 1
            assert len(force_login_calls) == 0

            # 3. After TTL expires, CLI launch forces fresh interactive login + resync!
            wall_now[0] += 200.0
            mono_now[0] += 10.0
            g3 = ensure_daemon_session(
                cfg,
                target_label="codex",
                client=client,
                token_provider=fake_token_provider,
                force_login_fn=fake_force_login,
                status_printer=lambda _m: None,
            )
            assert g3.refreshed is True
            assert force_login_calls == ["https://ws.example.com"]
        finally:
            server.stop()
            t.join(timeout=5)

    def test_cli_gate_blocks_launch_when_login_cancelled(self, tmp_path: Path):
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
            svc, socket_dir_owner_uid=os.getuid(), stop_at=root, socket_mode=0o600
        )
        server.bind()
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            client = DaemonClient(
                sock_path,
                allowed_server_uids=frozenset({os.getuid()}),
                expected_dir_owner_uid=os.getuid(),
                stop_at=root,
            )
            with pytest.raises(DaemonGateError, match="did not complete"):
                ensure_daemon_session(
                    cfg,
                    target_label="claude",
                    client=client,
                    token_provider=lambda _ws, _i: None,
                    status_printer=lambda _m: None,
                )
        finally:
            server.stop()
            t.join(timeout=5)


class TestDesktopLaunchGate:
    def test_standby_idle_then_blocks_desktop_app_signs_in_and_relaunches(self, tmp_path: Path):
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        policy_dir = root / "policy"
        run_dir.mkdir(mode=0o755)
        policy_dir.mkdir(mode=0o755)

        sock_path = run_dir / "writer.sock"
        claude_file = policy_dir / "managed-settings.json"
        mono_now = [100.0]
        wall_now = [1_700_000_000.0]

        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file}),
            allowed_inplace_paths=frozenset(),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude", "codex"),
            session_ttl_seconds=120,
            socket_path=sock_path,
            state_path=run_dir / "state.json",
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
            baseline_builder=lambda _ag: {claude_file: '{"allowedProviders": []}'},
            min_refresh_gap_seconds=1.0,
            clock=lambda: mono_now[0],
            wall_clock=lambda: wall_now[0],
        )
        server = WriterUnixServer(
            svc, socket_dir_owner_uid=os.getuid(), stop_at=root, socket_mode=0o600
        )
        server.bind()
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            client = DaemonClient(
                sock_path,
                allowed_server_uids=frozenset({os.getuid()}),
                expected_dir_owner_uid=os.getuid(),
                stop_at=root,
            )
            running_apps: list[RunningDesktopApp] = []
            quit_calls: list[str] = []
            relaunch_calls: list[str] = []
            force_logins: list[str] = []

            gate = DesktopLaunchGate(
                cfg,
                client,
                list_apps_fn=lambda _bids: list(running_apps),
                quit_app_fn=lambda app: quit_calls.append(app.bundle_id) or True,
                relaunch_app_fn=lambda bid: relaunch_calls.append(bid) or True,
                notify_fn=lambda _t, _m: None,
                token_provider=lambda _ws, _i: "tok_alice",
                force_login_fn=lambda ws: force_logins.append(ws),
                clock=lambda: mono_now[0],
            )

            # 1. Inactive at OS login: no apps running -> completely idle, zero prompts.
            assert gate.poll_once() == "idle"
            assert quit_calls == []
            assert relaunch_calls == []

            # 2. User launches Claude Desktop while signed_out -> quits, configures, relaunches!
            running_apps.append(
                RunningDesktopApp(
                    bundle_id="com.anthropic.claudefordesktop",
                    pid=4242,
                    display_name="Claude Desktop",
                )
            )
            assert gate.poll_once() == "intercepted_and_relaunched"
            assert quit_calls == ["com.anthropic.claudefordesktop"]
            assert relaunch_calls == ["com.anthropic.claudefordesktop"]

            # 3. Now daemon is ready -> Claude Desktop is allowed to run undisturbed.
            assert gate.poll_once() == "allowed"
            assert len(quit_calls) == 1

            # 4. After TTL expires, Codex Desktop launch is blocked, forces fresh login, relaunches!
            wall_now[0] += 200.0
            mono_now[0] += 10.0
            running_apps[:] = [
                RunningDesktopApp(bundle_id="com.openai.codex", pid=5353, display_name="Codex")
            ]
            assert gate.poll_once() == "intercepted_and_relaunched"
            assert quit_calls == ["com.anthropic.claudefordesktop", "com.openai.codex"]
            assert force_logins == ["https://ws.example.com"]
            assert relaunch_calls == ["com.anthropic.claudefordesktop", "com.openai.codex"]
        finally:
            server.stop()
            t.join(timeout=5)

    def test_desktop_gate_leaves_app_closed_when_login_cancelled(self, tmp_path: Path):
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
            svc, socket_dir_owner_uid=os.getuid(), stop_at=root, socket_mode=0o600
        )
        server.bind()
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            client = DaemonClient(
                sock_path,
                allowed_server_uids=frozenset({os.getuid()}),
                expected_dir_owner_uid=os.getuid(),
                stop_at=root,
            )
            quit_calls: list[str] = []
            relaunch_calls: list[str] = []
            gate = DesktopLaunchGate(
                cfg,
                client,
                list_apps_fn=lambda _b: [
                    RunningDesktopApp("com.anthropic.claudefordesktop", 4242, "Claude Desktop")
                ],
                quit_app_fn=lambda app: quit_calls.append(app.bundle_id) or True,
                relaunch_app_fn=lambda bid: relaunch_calls.append(bid) or True,
                notify_fn=lambda _t, _m: None,
                token_provider=lambda _ws, _i: None,
            )
            assert gate.poll_once() == "blocked_auth_failed"
            assert quit_calls == ["com.anthropic.claudefordesktop"]
            assert relaunch_calls == []
        finally:
            server.stop()
            t.join(timeout=5)


class TestAuditHardeningStage4:
    def test_upgrade_from_no_ttl_state_enforces_new_ttl(self, tmp_path: Path):
        """Regression guard for H1: Stage-3 / TTL=0 state without expires_at_epoch must expire."""
        root = _make_secure_root(tmp_path)
        policy_dir = root / "policy"
        policy_dir.mkdir(mode=0o755)
        claude_file = policy_dir / "managed-settings.json"
        claude_file.write_text('{"env": {"ANTHROPIC_BASE_URL": "https://live"}}', encoding="utf-8")

        state_path = root / "state.json"
        state_path.write_text(
            json.dumps(
                {
                    "last_user": "alice@databricks.com",
                    "last_refresh_at": "2026-12-07T00:00:00Z",
                    "expires_at_epoch": None,
                }
            ),
            encoding="utf-8",
        )
        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file}),
            allowed_inplace_paths=frozenset(),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            session_ttl_seconds=300,
            socket_path=root / "w.sock",
            state_path=state_path,
        )
        svc = WriterService(
            cfg,
            writer_fs=fs,
            baseline_builder=lambda _ag: {
                claude_file: json.dumps({"apiKeyHelper": "/usr/bin/false"})
            },
            wall_clock=lambda: 1_900_000_000.0,
        )
        st = svc.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=501))
        assert st.ok is True
        assert st.status == "expired"
        assert st.expired is True
        assert (
            json.loads(claude_file.read_text(encoding="utf-8"))["apiKeyHelper"] == "/usr/bin/false"
        )

    def test_shortened_ttl_and_clock_rollback_expire_session(self, tmp_path: Path):
        """Regression guard for M1: shortening TTL or rolling clock back triggers expiry."""
        root = _make_secure_root(tmp_path)
        policy_dir = root / "policy"
        policy_dir.mkdir(mode=0o755)
        claude_file = policy_dir / "managed-settings.json"
        state_path = root / "state.json"

        # Pretend session refreshed at epoch 1_700_000_000 with TTL=86400.
        state_path.write_text(
            json.dumps(
                {
                    "last_user": "alice@databricks.com",
                    "last_refresh_epoch": 1_700_000_000.0,
                    "expires_at_epoch": 1_700_086_400.0,
                }
            ),
            encoding="utf-8",
        )
        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file}),
            allowed_inplace_paths=frozenset(),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            session_ttl_seconds=300,
            socket_path=root / "w.sock",
            state_path=state_path,
        )
        wall = [1_700_000_400.0]
        svc = WriterService(
            cfg,
            writer_fs=fs,
            baseline_builder=lambda _ag: {claude_file: '{"apiKeyHelper": "/usr/bin/false"}'},
            wall_clock=lambda: wall[0],
        )
        st = svc.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=501))
        assert st.status == "expired"

        # Clock rollback (> 60s before last_refresh_epoch) also expires fail-closed.
        state_path.write_text(
            json.dumps(
                {
                    "last_user": "alice@databricks.com",
                    "last_refresh_epoch": 1_700_000_000.0,
                    "expires_at_epoch": 1_700_000_300.0,
                }
            ),
            encoding="utf-8",
        )
        wall[0] = 1_699_999_000.0
        svc2 = WriterService(
            cfg,
            writer_fs=fs,
            baseline_builder=lambda _ag: {claude_file: '{"apiKeyHelper": "/usr/bin/false"}'},
            wall_clock=lambda: wall[0],
        )
        st2 = svc2.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=501))
        assert st2.status == "expired"

    def test_failed_baseline_restore_persists_pending_and_retries_per_file(self, tmp_path: Path):
        """Regression guard for H2 & H4: one broken target doesn't skip others and retries."""
        root = _make_secure_root(tmp_path)
        policy_dir = root / "policy"
        prefs_dir = root / "ManagedPreferences"
        policy_dir.mkdir(mode=0o755)
        prefs_dir.mkdir(mode=0o755)

        claude_file = policy_dir / "managed-settings.json"
        plist_file = prefs_dir / "com.anthropic.claudefordesktop.plist"
        claude_file.write_text('{"live": true}', encoding="utf-8")
        # Make plist_file a symlink so its in-place baseline restore fails while claude succeeds.
        victim = root / "victim.plist"
        victim.write_bytes(b"victim")
        plist_file.symlink_to(victim)

        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file}),
            allowed_inplace_paths=frozenset({plist_file}),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            session_ttl_seconds=300,
            socket_path=root / "w.sock",
            state_path=root / "state.json",
            desktop_plist_path=plist_file,
        )
        cfg.state_path.write_text(
            json.dumps(
                {
                    "last_user": "alice@databricks.com",
                    "last_refresh_epoch": 1_700_000_000.0,
                    "expires_at_epoch": 1_700_000_300.0,
                }
            ),
            encoding="utf-8",
        )
        svc = WriterService(
            cfg,
            writer_fs=fs,
            baseline_builder=lambda _ag: {
                claude_file: '{"apiKeyHelper": "/usr/bin/false"}',
                plist_file: "<plist>deny</plist>",
            },
            wall_clock=lambda: 1_700_000_500.0,
        )
        st1 = svc.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=501))
        assert st1.status == "expired_unenforced"
        assert st1.expired is True
        # Claude Code baseline WAS restored even though Desktop plist failed!
        assert (
            json.loads(claude_file.read_text(encoding="utf-8"))["apiKeyHelper"] == "/usr/bin/false"
        )
        assert victim.read_bytes() == b"victim"

        # Fix the plist (replace symlink with real file) -> next status retries and clears pending.
        plist_file.unlink()
        plist_file.write_bytes(b"old-plist")
        os.chmod(plist_file, 0o644)
        st2 = svc.handle_request(DaemonRequest(command="status"), PeerCredentials(uid=501))
        assert st2.status == "expired"
        assert plist_file.read_bytes() == b"<plist>deny</plist>"

    def test_broken_desktop_plist_does_not_fail_cli_refresh(self, tmp_path: Path):
        """Regression guard for H4: broken Desktop plist warns without blocking CLI refresh."""
        root = _make_secure_root(tmp_path)
        policy_dir = root / "policy"
        prefs_dir = root / "ManagedPreferences"
        policy_dir.mkdir(mode=0o755)
        prefs_dir.mkdir(mode=0o755)

        claude_file = policy_dir / "managed-settings.json"
        plist_file = prefs_dir / "com.anthropic.claudefordesktop.plist"
        # Missing plist -> Desktop step skips with warning, CLI refresh succeeds.
        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file}),
            allowed_inplace_paths=frozenset({plist_file}),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            socket_path=root / "w.sock",
            state_path=root / "state.json",
            desktop_plist_path=plist_file,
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
            desktop_plist_builder=lambda _ws, _raw, _tok: (_ for _ in ()).throw(
                RuntimeError("boom")
            ),
        )
        r = svc.handle_request(
            DaemonRequest(command="refresh", access_token="tok_alice"),
            PeerCredentials(uid=501),
        )
        assert r.ok is True
        assert r.status == "applied"
        assert json.loads(claude_file.read_text(encoding="utf-8")) == {"ok": True}

    def test_default_user_token_provider_restores_databricks_env(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Regression guard for M4: in-process gate must not wipe caller's DATABRICKS_* vars."""
        from ucode import databricks
        from ucode.daemon.agent import default_user_token_provider

        monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "my-custom-profile")
        monkeypatch.setattr(
            databricks,
            "_get_databricks_token_for_profile",
            lambda *a, **kw: "tok_ok",
        )
        assert default_user_token_provider("https://ws.example.com", False) == "tok_ok"
        assert os.environ.get("DATABRICKS_CONFIG_PROFILE") == "my-custom-profile"

    def test_desktop_gate_silently_refreshes_while_ready_on_interval(self, tmp_path: Path):
        """Regression guard for M2: standby loop picks up admin updates on refresh_interval."""
        root = _make_secure_root(tmp_path)
        run_dir = root / "run"
        policy_dir = root / "policy"
        run_dir.mkdir(mode=0o755)
        policy_dir.mkdir(mode=0o755)

        sock_path = run_dir / "writer.sock"
        claude_file = policy_dir / "managed-settings.json"
        mono = [100.0]
        wall = [1_700_000_000.0]
        update_ver = ["2026-12-07T00:00:00Z"]

        fs = AllowlistedWriterFS(
            allowed_replace_paths=frozenset({claude_file}),
            allowed_inplace_paths=frozenset(),
            expected_owner_uid=os.getuid(),
            stop_at=root,
        )
        cfg = DaemonConfig(
            workspace="https://ws.example.com",
            agents=("claude",),
            refresh_interval_seconds=300,
            session_ttl_seconds=86_400,
            socket_path=sock_path,
            state_path=run_dir / "state.json",
        )
        svc = WriterService(
            cfg,
            writer_fs=fs,
            scim_fetcher=lambda _ws, _tok: {"active": True, "userName": "alice@databricks.com"},
            config_fetcher=lambda _ws, _tok: {
                "update_time": update_ver[0],
                "enabled_agents": {"claude": {}},
            },
            plan_builder=lambda _ws, raw, _ag, _tok: {
                claude_file: json.dumps({"ver": raw["update_time"]})
            },
            min_refresh_gap_seconds=1.0,
            clock=lambda: mono[0],
            wall_clock=lambda: wall[0],
        )
        server = WriterUnixServer(
            svc, socket_dir_owner_uid=os.getuid(), stop_at=root, socket_mode=0o600
        )
        server.bind()
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            client = DaemonClient(
                sock_path,
                allowed_server_uids=frozenset({os.getuid()}),
                expected_dir_owner_uid=os.getuid(),
                stop_at=root,
            )
            gate = DesktopLaunchGate(
                cfg,
                client,
                list_apps_fn=lambda _b: [
                    RunningDesktopApp("com.anthropic.claudefordesktop", 4242, "Claude Desktop")
                ],
                quit_app_fn=lambda _a: True,
                relaunch_app_fn=lambda _b: True,
                notify_fn=lambda _t, _m: None,
                token_provider=lambda _ws, inter: "tok_alice" if not inter else None,
                clock=lambda: mono[0],
            )
            # First run signs in and applies v1.
            assert gate.poll_once() == "intercepted_and_relaunched"
            assert json.loads(claude_file.read_text(encoding="utf-8"))["ver"] == update_ver[0]

            # Admin publishes v2; after refresh_interval elapses, allowed poll refreshes silently!
            update_ver[0] = "2026-12-07T01:00:00Z"
            mono[0] += 305.0
            assert gate.poll_once() == "allowed"
            assert json.loads(claude_file.read_text(encoding="utf-8"))["ver"] == update_ver[0]
        finally:
            server.stop()
            t.join(timeout=5)
