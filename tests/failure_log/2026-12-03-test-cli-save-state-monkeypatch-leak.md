- date: 2026-12-03
- test: `tests/test_cowork_routing.py::test_cli_controls_without_workspace_skills_or_connectors`
- kind: test bug
- PR: #2003

`tests/test_cli.py::no_state_writes` used `unittest.mock.patch` without taking `monkeypatch`, so tests in `tests/test_cli.py` that called `monkeypatch.setattr(cli_mod, "save_state", ...)` tore down `no_state_writes` first and then had `monkeypatch.undo()` restore the stale `MagicMock` onto `ucode.cli.save_state` for the rest of the xdist worker's lifetime, breaking `tests/test_cowork_routing.py` on shard 19/24. Switched `no_state_writes` to use `monkeypatch.setattr` so teardown is strictly LIFO.
