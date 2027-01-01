"""CUJ: configure Pi in a fresh home, use it, and undo ug's setup with `ug revert`."""

import pytest
from utils.evidence import FileTask, assert_no_bearer_on_disk
from utils.terminal import TerminalProcess

pytestmark = [pytest.mark.live, pytest.mark.pi]

# ug points Pi at an isolated agent directory under its own state dir; the user's
# real ~/.pi must never be touched.
GENERATED_CONFIG = ".ucode/pi-home/.pi/agent/models.json"
GENERATED_SETTINGS = ".ucode/pi-home/.pi/agent/settings.json"
GENERATED_MODEL_BACKUP = ".ucode/pi-models.backup.json"
GENERATED_SETTINGS_BACKUP = ".ucode/pi-settings.backup.json"


def test_ug_configure_pi_empty_home_revert_lifecycle(live_session, workspace):
    """Scenario: with no pre-existing Pi configuration, configure Pi against the real
    workspace, complete a real headless Read task (`ug pi -- --print <prompt>`), then run
    `ug revert` twice.

    Expected: the task exits zero and its final answer contains the fixture's value.
    After the revert, ug's generated Pi models.json (which carries the gateway providers,
    keys, and token) and its settings.json, plus both of ug's backups, are gone; no file
    under the home holds the bearer; `ug status` reports Not Configured; and a repeated
    revert still succeeds. Limits: the run uses the workspace's own discovered Pi model;
    `pi --print` prints only the final answer, so the answer value in stdout is the
    completion evidence and request counts are not checked.
    """
    session = live_session
    task = FileTask(session)
    config = session.home / GENERATED_CONFIG
    settings = session.home / GENERATED_SETTINGS

    session.run(
        "configure",
        "--agents",
        "pi",
        "--workspace",
        workspace,
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
        timeout=240,
    )
    assert config.is_file(), "configure did not write Pi's models config"
    assert settings.is_file(), "configure did not write Pi's settings"

    result = session.run(
        "pi",
        "--",
        "--print",
        task.prompt,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert task.value in result.stdout, result.stdout

    with TerminalProcess(session, "ug", [str(session.binary), "revert"], "revert") as terminal:
        terminal.finish()
    assert not config.exists(), "ug's generated Pi models config survived revert"
    assert not settings.exists(), "ug's generated Pi settings survived revert"
    assert not (session.home / GENERATED_MODEL_BACKUP).exists(), "ug left its Pi model backup"
    assert not (session.home / GENERATED_SETTINGS_BACKUP).exists(), "ug left its Pi settings backup"
    assert_no_bearer_on_disk(session)
    assert "Not Configured" in session.run("status").stdout
    with TerminalProcess(
        session, "ug", [str(session.binary), "revert"], "repeat-revert"
    ) as terminal:
        terminal.finish()
