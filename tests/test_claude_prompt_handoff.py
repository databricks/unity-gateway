"""First-prompt hold ownership before CLI hook activation."""

from ucode.smart_routing import claude_hooks


def test_first_prompt_hold_only_owns_its_held_prompt(tmp_path, monkeypatch):
    socket_path = tmp_path / "first.sock"
    monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
    assert not claude_hooks.first_prompt_hold_owns("fix it")
    socket_path.touch()
    assert claude_hooks.first_prompt_hold_owns("fix it")
    held = claude_hooks.held_prompt_record(socket_path)
    held.write_text("fix it", encoding="utf-8")
    assert claude_hooks.first_prompt_hold_owns("fix it")
    assert not claude_hooks.first_prompt_hold_owns("another prompt")
    assert not claude_hooks.first_prompt_hold_owns("/compact")
    held.write_text("", encoding="utf-8")
    assert not claude_hooks.first_prompt_hold_owns("fix it")
