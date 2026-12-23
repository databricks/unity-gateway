"""Isolation for tests of Databricks CLI authentication."""


def isolate_auth_paths(monkeypatch, tmp_path):
    import ucode.config_io as config_io
    import ucode.state as state

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "databrickscfg"))
    monkeypatch.setattr(config_io, "APP_DIR", tmp_path / ".ucode")
    monkeypatch.setattr(state, "APP_DIR", tmp_path / ".ucode")
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / ".ucode" / "state.json")
