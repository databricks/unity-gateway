"""Telling whether a loopback connection's other end runs as this user."""

from __future__ import annotations

import os
import socket
import sys

import pytest

from ucode.os_compatibility import loopback_peer_cross_os as peer


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/net/tcp")
def test_a_connection_from_this_user_is_recognized():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)) as client:
            accepted, (_host, peer_port) = server.accept()
            with accepted:
                assert peer_port == client.getsockname()[1]
                assert peer.same_user(peer_port, port)
                assert not peer.same_user(peer_port, port + 1 if port < 65535 else port - 1)


def _table(tmp_path, uid: int, *, time_wait_first: bool = False):
    path = tmp_path / "tcp"
    row = "0100007F:C350 0100007F:B9FF {st} 00000000:00000000 00:00000000 00000000 {uid} 0 1\n"
    rows = [row.format(st="06", uid=0)] if time_wait_first else []
    rows.append(row.format(st="01", uid=uid))
    path.write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n"
        + "".join(f"   {i}: {r}" for i, r in enumerate(rows))
    )
    return (path,)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX uids")
def test_linux_table_matches_the_exact_connection_and_owner(tmp_path):
    ours = _table(tmp_path, os.getuid())
    assert peer._linux_same_user(0xC350, 0xB9FF, ours)
    assert not peer._linux_same_user(0xB9FF, 0xC350, ours)
    assert not peer._linux_same_user(0xC350, 0xB9FF, _table(tmp_path, os.getuid() + 1))
    # A closed connection on the same ports, owned by no process, doesn't hide the live one.
    assert peer._linux_same_user(
        0xC350, 0xB9FF, _table(tmp_path, os.getuid(), time_wait_first=True)
    )


def test_lsof_output_needs_this_users_socket_for_the_connection():
    output = "p123\nu501\nf9\nn127.0.0.1:50000->127.0.0.1:47615\n"
    assert peer._lsof_has_peer(output, 50000, 47615, 501)
    assert not peer._lsof_has_peer(output, 50000, 47615, 502)
    # The relay's own accepted socket lists the same pair the other way round.
    reverse = "p9\nu501\nf3\nn127.0.0.1:47615->127.0.0.1:50000\n"
    assert not peer._lsof_has_peer(reverse, 50000, 47615, 501)


def test_windows_ports_are_read_in_network_byte_order():
    assert peer._network_port(0x3FBA) == 47679
    assert peer._network_port(socket.htons(47615)) == 47615


def test_a_failed_lookup_counts_as_another_user(monkeypatch):
    def broken(*_args):
        raise OSError("no table")

    monkeypatch.setattr(peer, "_linux_same_user", broken)
    monkeypatch.setattr(peer, "_macos_same_user", broken)
    monkeypatch.setattr(peer, "_windows_same_user", broken)
    assert not peer.same_user(50000, 47615)
