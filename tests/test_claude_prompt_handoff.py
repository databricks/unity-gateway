"""First-prompt hold ownership before CLI hook activation."""

import hashlib
import socket
import sys
from pathlib import Path

import pytest

from ucode.smart_routing import claude_hooks


@pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
def test_first_prompt_hold_matches_a_private_prompt_digest(tmp_path, monkeypatch):
    socket_path = tmp_path / "first.sock"
    monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(socket_path))
        server.listen(8)
        held = claude_hooks.held_prompt_record(socket_path)
        held.write_text(hashlib.sha256(b"private task").hexdigest(), encoding="utf-8")
        assert claude_hooks.first_prompt_hold_owns("private task")
        assert not claude_hooks.first_prompt_hold_owns("different task")


@pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
def test_first_prompt_hold_only_owns_its_held_prompt(tmp_path, monkeypatch):
    socket_path = tmp_path / "first.sock"
    monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
    assert not claude_hooks.first_prompt_hold_owns("fix it")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(socket_path))
        server.listen(8)
        # A live socket with no record still owns its first pending prompt.
        assert claude_hooks.first_prompt_hold_owns("fix it")
        held = claude_hooks.held_prompt_record(socket_path)
        held.write_text(claude_hooks.HOLD_PENDING, encoding="utf-8")
        assert claude_hooks.first_prompt_hold_owns("fix it")
        held.write_text(claude_hooks.HOLD_FAILED, encoding="utf-8")
        assert not claude_hooks.first_prompt_hold_owns("fix it")
        held.write_text(hashlib.sha256(b"fix it").hexdigest(), encoding="utf-8")
        assert claude_hooks.first_prompt_hold_owns("fix it")
        assert not claude_hooks.first_prompt_hold_owns("another prompt")
        assert not claude_hooks.first_prompt_hold_owns("/compact")
        held.write_text("", encoding="utf-8")
        assert not claude_hooks.first_prompt_hold_owns("fix it")


def test_missing_socket_family_does_not_claim_a_prompt(tmp_path, monkeypatch):
    socket_path = tmp_path / "first.sock"
    socket_path.touch()
    monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
    monkeypatch.delattr(claude_hooks.socket, "AF_UNIX", raising=False)
    assert not claude_hooks.first_prompt_hold_owns("fix it")


@pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
def test_retirement_between_the_existence_check_and_the_read_releases_ownership(
    tmp_path, monkeypatch
):
    socket_path = tmp_path / "first.sock"
    monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
    real_exists = Path.exists
    retired = []

    def exists_then_retire(self):
        found = real_exists(self)
        if self == socket_path and not retired:
            retired.append(True)
            self.unlink()
            claude_hooks.held_prompt_record(self).unlink(missing_ok=True)
        return found

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(socket_path))
        server.listen(8)
        claude_hooks.held_prompt_record(socket_path).write_text(
            hashlib.sha256(b"fix it").hexdigest(), encoding="utf-8"
        )
        assert claude_hooks.first_prompt_hold_owns("fix it")
        monkeypatch.setattr(Path, "exists", exists_then_retire)
        assert not claude_hooks.first_prompt_hold_owns("fix it")
        assert retired == [True]
