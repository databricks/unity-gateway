"""CUJs for undoing opencode's ug setup."""

import pytest
from utils.evidence import FileTask

pytestmark = [pytest.mark.live, pytest.mark.opencode]


def test_ug_revert_opencode_leaves_nothing_for_a_new_user(live_session, workspace):
    """Scenario: with no OpenCode settings of their own, configure, use the agent, then revert.

    Expected: the agent works, and revert removes ug's OpenCode config and its token. The launch
    rewrites the config that configure made, which must not be kept as the user's original.
    """
    session = live_session
    task = FileTask(session)
    config = session.home / ".ucode/opencode-xdg/opencode/opencode.json"
    session.run(
        "configure",
        "--agents",
        "opencode",
        "--workspace",
        workspace,
        "--skip-validate",
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
    )
    result = session.run(
        "opencode", "--", "run", "--format", "json", "--auto", task.prompt, timeout=180
    )
    task.assert_headless_answer("opencode", result)
    assert config.is_file()

    session.run("revert")

    assert not config.exists()
    with_token = [
        str(path.relative_to(session.home))
        for path in (session.home / ".ucode").rglob("*")
        if path.is_file() and session.env["DATABRICKS_BEARER"] in path.read_text(errors="replace")
    ]
    assert with_token == []
