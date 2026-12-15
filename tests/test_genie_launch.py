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
