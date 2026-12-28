"""CUJ: configure Kilo in a fresh home, use it, and undo ug's setup with `ug revert`."""

import pytest
from utils.evidence import FileTask, assert_no_bearer_on_disk
from utils.terminal import TerminalProcess

pytestmark = [pytest.mark.live, pytest.mark.kilo]

# ug isolates Kilo's config under its own XDG root; the user's real
# ~/.config/kilo must never be touched.
GENERATED_CONFIG = ".ucode/kilo-xdg/kilo/kilo.json"
GENERATED_BACKUP = ".ucode/kilo-config.backup.json"


def test_ug_configure_kilo_empty_home_revert_lifecycle(live_session, workspace):
    """Scenario: with no pre-existing Kilo configuration, configure Kilo against the real
    workspace, complete a real headless Read task (`ug kilo -- run <prompt>`), then run
    `ug revert` twice.

    Expected: the task exits zero and its final output contains the fixture's value.
    After the revert, ug's generated kilo.json (which carries the gateway provider,
    headers, and token) and its backup are gone, no file under the home holds the bearer,
    the user's own `~/.config/kilo` directory was never created, `ug status` reports
    Not Configured, and a repeated revert still succeeds. Limits: the run uses the
    workspace's own discovered Kilo model; `kilo run` prints only its final answer, so
    the answer value in stdout is the completion evidence and request counts are not
    checked.
    """
    session = live_session
    task = FileTask(session)
    config = session.home / GENERATED_CONFIG
    user_config_dir = session.home / ".config/kilo"

    session.run(
        "configure",
        "--agents",
        "kilo",
        "--workspace",
        workspace,
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
        timeout=240,
    )
    assert config.is_file(), "configure did not write Kilo's config"

    result = session.run(
        "kilo",
        "--",
        "run",
        task.prompt,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert task.value in result.stdout, result.stdout

    with TerminalProcess(session, "ug", [str(session.binary), "revert"], "revert") as terminal:
        terminal.finish()
    assert not config.exists(), "ug's generated Kilo config survived revert"
    assert not (session.home / GENERATED_BACKUP).exists(), "ug left its Kilo backup behind"
    assert not user_config_dir.exists(), "ug touched the user's own Kilo config directory"
    assert_no_bearer_on_disk(session)
    assert "Not Configured" in session.run("status").stdout
    with TerminalProcess(
        session, "ug", [str(session.binary), "revert"], "repeat-revert"
    ) as terminal:
        terminal.finish()
