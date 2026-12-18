"""Tests for the Genie Code CLI launcher."""

import os

import pytest
from typer.testing import CliRunner

from ucode.cli import app


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ([], ["genie"]),
        (["resume", "--last"], ["genie", "resume", "--last"]),
        (
            ["mcp", "add", "example", "--", "program", "--flag"],
            ["genie", "mcp", "add", "example", "--", "program", "--flag"],
        ),
        (["--", "--help"], ["genie", "--help"]),
    ],
)
def test_genie_forwards_native_arguments(monkeypatch, arguments, expected):
    calls = []
    monkeypatch.setattr("ucode.cli.shutil.which", lambda name: "/bin/genie")
    monkeypatch.setattr("ucode.launcher.exec_or_spawn", calls.append)
    result = CliRunner().invoke(app, ["genie", *arguments])
    assert result.exit_code == 0, result.output
    assert calls == [expected]


def test_genie_missing_binary_points_to_installation(monkeypatch):
    monkeypatch.setattr("ucode.cli.shutil.which", lambda name: None)
    result = CliRunner().invoke(app, ["genie"])
    assert result.exit_code == 1
    assert "genie-code-cli" in result.output


def test_genie_drops_inherited_agent_attribution(monkeypatch):
    monkeypatch.setenv("UG_HEADERS", "Databricks-Custom-Coding-Agent: parent\nX-Test: keep")
    monkeypatch.setattr("ucode.cli.shutil.which", lambda name: "/bin/genie")
    headers = []
    monkeypatch.setattr(
        "ucode.launcher.exec_or_spawn", lambda argv: headers.append(os.environ.get("UG_HEADERS"))
    )
    result = CliRunner().invoke(app, ["genie"])
    assert result.exit_code == 0, result.output
    assert headers == ["X-Test: keep"]


def test_genie_installs_when_accepted(monkeypatch, metrics_recorder):
    from ucode import metrics
    from ucode.agents import genie

    binaries = iter([None, "/installed/genie"])
    monkeypatch.setattr(genie, "resolve_binary", lambda: next(binaries))
    monkeypatch.setattr("ucode.cli.prompt_yes_no_default", lambda *args, **kwargs: True)
    installed = []
    launches = []
    monkeypatch.setattr(genie, "install_binary", lambda: installed.append(True))
    monkeypatch.setattr("ucode.cli.load_state", lambda: {})
    monkeypatch.setattr("ucode.launcher.exec_or_spawn", launches.append)
    result = CliRunner().invoke(app, ["genie", "resume", "--last"])
    assert result.exit_code == 0, result.output
    assert installed == [True]
    assert launches == [["/installed/genie", "resume", "--last"]]
    assert any(
        metric == metrics.DEPENDENCY_INSTALL_DURATION_MS
        for _, metric, _, _ in metrics_recorder.pending
    )


def test_genie_launcher_attribution_is_scoped(monkeypatch):
    monkeypatch.setattr("ucode.cli.shutil.which", lambda name: "/bin/genie")
    monkeypatch.setattr("ucode.cli.load_state", lambda: {})
    monkeypatch.setenv("GENIE_LAUNCHER", "parent")
    observed = []
    monkeypatch.setattr(
        "ucode.launcher.exec_or_spawn", lambda argv: observed.append(os.environ["GENIE_LAUNCHER"])
    )
    result = CliRunner().invoke(app, ["genie"])
    assert result.exit_code == 0, result.output
    assert observed == ["ug"]
    assert os.environ["GENIE_LAUNCHER"] == "parent"
