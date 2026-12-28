"""CUJ: revert after ug was used on two workspaces in one home."""

import os

import pytest
from utils.evidence import FileTask, assert_no_bearer_on_disk
from utils.terminal import TerminalProcess

pytestmark = [pytest.mark.workspace_switch, pytest.mark.claude]


def test_ug_configure_claude_multi_workspace_revert(live_session, workspace, second_workspace):
    """Scenario: seed a user-owned `~/.claude/settings.json`, configure Claude on workspace A
    (the unmanaged second workspace), launch Claude with `--workspace B` (which auto-configures
    the managed primary workspace for this session), run `ug revert`, launch on B again, and
    revert again.

    Expected: both launches complete a real Read task through the gateway. After the final
    revert, the user's seeded settings file is byte-identical to the original, ug's generated
    `~/.claude/ucode-settings.json` is gone (a revert must delete ug's own generated config
    rather than restore or leave it, and its token with it), no file under the home holds the
    bearer, `ug status` reports Not Configured, and the other workspace's managed record never
    turns the later revert into a deletion of the user's file. Limits: workspace B is the
    managed e2e workspace, so its launch also applies the admin's published config; the
    journeys do not assert the intermediate state between the two reverts.
    """
    session = live_session
    task = FileTask(session)
    user_path = session.home / ".claude/settings.json"
    generated = session.home / ".claude/ucode-settings.json"
    original = '{"permissions":{"allow":["Read"]},"env":{"UG_USER_SETTING":"keep"}}\n'
    user_path.parent.mkdir(parents=True)
    user_path.write_text(original)
    primary_bearer = session.env["DATABRICKS_BEARER"]

    # Workspace A: the unmanaged second workspace, authenticated with its own bearer.
    session.env["DATABRICKS_BEARER"] = os.environ["DATABRICKS_SECOND_BEARER"]
    session.run(
        "configure",
        "--agents",
        "claude",
        "--workspace",
        second_workspace,
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
        timeout=240,
    )
    assert "claude" in session.workspace_state()["available_tools"]

    # Workspace B: one launch auto-configures it and completes a real task there.
    session.env["DATABRICKS_BEARER"] = primary_bearer
    result = session.run(
        "claude",
        "--workspace",
        workspace,
        "--",
        "-p",
        task.prompt,
        "--output-format",
        "json",
        "--allowedTools",
        "Read",
        timeout=180,
    )
    task.assert_headless_answer("claude", result)

    with TerminalProcess(session, "ug", [str(session.binary), "revert"], "revert") as terminal:
        terminal.finish()

    result = session.run(
        "claude",
        "--workspace",
        workspace,
        "--",
        "-p",
        task.prompt,
        "--output-format",
        "json",
        "--allowedTools",
        "Read",
        timeout=180,
    )
    task.assert_headless_answer("claude", result)

    with TerminalProcess(
        session, "ug", [str(session.binary), "revert"], "repeat-revert"
    ) as terminal:
        terminal.finish()
    assert user_path.read_text() == original, "the user's own settings file did not survive"
    assert not generated.exists(), "ug's generated Claude config was restored or left behind"
    assert_no_bearer_on_disk(session)
    assert "Not Configured" in session.run("status").stdout
