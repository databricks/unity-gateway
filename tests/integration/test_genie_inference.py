"""Opt-in live Genie Code CLI inference against an explicitly selected profile."""

import configparser
import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest
from utils.evidence import fresh_id

pytestmark = pytest.mark.genie


def test_ug_genie_live_inference(installed_binary, tmp_path):
    """Scenario: launch Genie through ug with an already onboarded OAuth profile.

    Expected: Genie uses the explicitly selected workspace profile and returns the
    requested value in a completed response. The test makes no profile selection.
    """
    profile = os.environ["UG_GENIE_TEST_PROFILE"]
    expected_workspace = os.environ["UCODE_TEST_WORKSPACE"].rstrip("/")
    genie_home = Path(os.environ["UG_GENIE_TEST_HOME"])
    native_config = tomllib.loads((genie_home / "config.toml").read_text())
    assert native_config["databricks_profile"] == profile
    profiles = configparser.ConfigParser()
    config_path = os.environ.get("DATABRICKS_CONFIG_FILE", str(Path.home() / ".databrickscfg"))
    assert profiles.read(config_path)
    assert profiles[profile]["host"].rstrip("/") == expected_workspace

    marker = "uggenie" + fresh_id()[:6]
    env = os.environ.copy()
    env["GENIE_HOME"] = str(genie_home)
    for key in (
        "DATABRICKS_TOKEN",
        "DATABRICKS_BEARER",
        "DATABRICKS_HOST",
        "DATABRICKS_CONFIG_PROFILE",
    ):
        env.pop(key, None)
    result = subprocess.run(
        [
            str(installed_binary),
            "genie",
            "exec",
            "--skip-git-repo-check",
            "--ephemeral",
            "--json",
            f"Respond with exactly {marker} and no other text.",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    messages = [
        event["item"]["text"]
        for event in events
        if event.get("type") == "item.completed"
        and event.get("item", {}).get("type") == "agent_message"
    ]
    assert any(marker in message for message in messages)
    assert any(event.get("type") == "turn.completed" for event in events)
