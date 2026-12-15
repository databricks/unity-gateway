"""A fake service manager for ug's background service: tests register real listeners, and nothing runs."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from ucode import background_service


@dataclass
class FakeBackgroundService:
    """``calls`` records each service-manager step; ``up`` and ``state`` drive the probe."""

    calls: list[tuple] = field(default_factory=list)
    up: bool = False
    state: str = "ours"


def fake_background_service(monkeypatch: pytest.MonkeyPatch) -> FakeBackgroundService:
    fake = FakeBackgroundService()

    def ensure(service, argv, *, restart=False, env=None):
        assert service is background_service.SERVICE
        fake.calls.append(("ensure", argv[1], restart))
        fake.up = True

    def remove(service, **_kwargs):
        if service is background_service.SERVICE:
            fake.calls.append(("remove",))
            fake.up = False
        return True

    def probe(**_):
        if not fake.up:
            return "down", frozenset()
        return fake.state, frozenset(background_service.listeners())

    monkeypatch.setattr(background_service, "ensure", ensure)
    monkeypatch.setattr(background_service, "remove", remove)
    monkeypatch.setattr(
        background_service,
        "installed",
        lambda service: fake.up and service is background_service.SERVICE,
    )
    monkeypatch.setattr(background_service, "ug_argv", lambda sub: ["/opt/ug/bin/ug", *sub])
    monkeypatch.setattr(background_service, "probe", probe)
    monkeypatch.setattr(background_service.time, "sleep", lambda seconds: None)
    monkeypatch.delenv(background_service.PORT_ENV, raising=False)
    return fake
