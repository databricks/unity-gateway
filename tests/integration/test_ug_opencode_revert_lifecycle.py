"""CUJ: configure OpenCode in a fresh home, use it, and undo ug's setup with `ug revert`."""

import pytest
from utils.evidence import FileTask, assert_no_bearer_on_disk
from utils.terminal import TerminalProcess

pytestmark = [pytest.mark.live, pytest.mark.opencode]

# ug isolates OpenCode's config under its own XDG root; the user's real
# ~/.config/opencode must never be touched.
GENERATED_CONFIG = ".ucode/opencode-xdg/opencode/opencode.json"
GENERATED_BACKUP = ".ucode/opencode-config.backup.json"


def test_ug_configure_opencode_empty_home_revert_lifecycle(live_session, workspace):
    """Scenario: with no pre-existing OpenCode configuration, configure OpenCode against the
    real workspace, complete a real headless Read task, then run `ug revert` twice.

    Expected: the task completes through the gateway with exit zero. After the revert,
    ug's generated opencode.json (which carries the gateway provider, headers, and token)
    and its backup are gone, no file under the home holds the bearer, the user's own
    `~/.config/opencode` directory was never created, `ug status` reports Not Configured,
    and a repeated revert still succeeds. Limits: the run uses the workspace's own
    discovered OpenCode model; request counts are not checked.
    """
    session = live_session
    task = FileTask(session)
    config = session.home / GENERATED_CONFIG
    user_config_dir = session.home / ".config/opencode"

    session.run(
        "configure",
        "--agents",
        "opencode",
        "--workspace",
        workspace,
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
        timeout=240,
    )
    assert config.is_file(), "configure did not write OpenCode's config"

    result = session.run(
        "opencode",
        "--",
        "run",
        "--format",
        "json",
        "--auto",
        task.prompt,
        timeout=180,
    )
    task.assert_headless_answer("opencode", result)

    with TerminalProcess(session, "ug", [str(session.binary), "revert"], "revert") as terminal:
        terminal.finish()
    assert not config.exists(), "ug's generated OpenCode config survived revert"
    assert not (session.home / GENERATED_BACKUP).exists(), "ug left its OpenCode backup behind"
    assert not user_config_dir.exists(), "ug touched the user's own OpenCode config directory"
    assert_no_bearer_on_disk(session)
    assert "Not Configured" in session.run("status").stdout
    with TerminalProcess(
        session, "ug", [str(session.binary), "revert"], "repeat-revert"
    ) as terminal:
        terminal.finish()
