"""A fake service manager for ug's login service: tests register real listeners, and nothing runs."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from ucode import login_service


@dataclass
class FakeLoginService:
    """``calls`` records each service-manager step; ``up`` and ``state`` drive the probe."""

    calls: list[tuple] = field(default_factory=list)
    up: bool = False
    state: str = "ours"


def fake_login_service(monkeypatch: pytest.MonkeyPatch) -> FakeLoginService:
    fake = FakeLoginService()

    def ensure(service, argv, *, restart=False, env=None):
        assert service is login_service.SERVICE
        fake.calls.append(("ensure", argv[1], restart))
        fake.up = True

    def remove(service):
        if service is login_service.SERVICE:
            fake.calls.append(("remove",))
            fake.up = False
        return True

    def probe(**_):
        if not fake.up:
            return "down", frozenset()
        return fake.state, frozenset(login_service.listeners())

    monkeypatch.setattr(login_service, "ensure", ensure)
    monkeypatch.setattr(login_service, "remove", remove)
    monkeypatch.setattr(login_service, "installed", lambda service: fake.up)
    monkeypatch.setattr(login_service, "ug_argv", lambda sub: ["/opt/ug/bin/ug", *sub])
    monkeypatch.setattr(login_service, "probe", probe)
    monkeypatch.setattr(login_service.time, "sleep", lambda seconds: None)
    monkeypatch.delenv(login_service.PORT_ENV, raising=False)
    return fake
