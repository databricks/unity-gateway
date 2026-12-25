"""CUJ: a personal Codex Desktop Smart Routing opt-in trusts only ug's hook in real Codex."""

import pytest
from utils.codex_desktop import (
    assert_only_ug_hook_newly_trusted,
    assert_user_hooks_unchanged_without_ug,
    write_trusted_user_hooks,
)
from utils.managed import use_smart_routing_fixture

pytestmark = [pytest.mark.managed_fixture, pytest.mark.codex, pytest.mark.codex_smart_routing]


def test_ug_codex_desktop_personal_opt_in_trusts_only_ug_hook(live_session, workspace):
    """Scenario: a user with their own Codex hooks, one already trusted, configures Codex on a
    workspace that does not turn Smart Routing on, runs `ug chatgpt-desktop-smart-routing on`,
    then `off`.

    Expected: after `on`, the pinned Codex app-server (queried directly, not through ug) lists
    ug's spawn and usage hooks, trusted at the hashes Codex computed for them, and `config.toml`
    gains only those trust records. The user's trusted hook keeps its record and stays trusted;
    the unreviewed hook stays untrusted. After `off`, ug's hooks and their records are gone and the
    user's hook entries and trust record are unchanged. Desktop launch and routed children are
    covered by the macOS and Windows desktop journeys. A user hook added after ug's is not
    covered (see tests/README.md).
    """
    session = live_session
    user_trust = write_trusted_user_hooks(session)
    use_smart_routing_fixture(session, "codex", workspace, smart_routing=False)
    session.run(
        "configure", "--agents", "codex", "--workspace", workspace, "--skip-upgrade", timeout=240
    )
    status = session.run("chatgpt-desktop-smart-routing", "status")
    assert "off for this workspace" in " ".join(status.stdout.split()), status.stdout

    session.run("chatgpt-desktop-smart-routing", "on", timeout=120)

    assert_only_ug_hook_newly_trusted(session, user_trust)
    status = session.run("chatgpt-desktop-smart-routing", "status")
    assert "on for this workspace" in " ".join(status.stdout.split()), status.stdout

    session.run("chatgpt-desktop-smart-routing", "off", timeout=120)

    assert_user_hooks_unchanged_without_ug(session, user_trust)
