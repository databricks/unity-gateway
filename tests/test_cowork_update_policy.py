import plistlib
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.owners import TestOwner

SCRIPT = Path(__file__).parents[1] / "scripts/cowork-inference/update-policy.py"
policy = runpy.run_path(str(SCRIPT))


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("existing", [None, {"disableAutoUpdates": False, "other": ["preserved"]}])
def test_macos_update_policy_preserves_existing_preferences(tmp_path, existing):
    path = tmp_path / "managed/desktop.plist"
    if existing is not None:
        path.parent.mkdir()
        path.write_bytes(plistlib.dumps(existing))
    policy["disable_macos_updates"](path)
    assert plistlib.loads(path.read_bytes()) == {**(existing or {}), "disableAutoUpdates": True}


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("original", [b"invalid plist", plistlib.dumps(["not a dictionary"])])
def test_macos_update_policy_does_not_replace_malformed_preferences(tmp_path, original):
    path = tmp_path / "desktop.plist"
    path.write_bytes(original)
    with pytest.raises(ValueError):
        policy["disable_macos_updates"](path)
    assert path.read_bytes() == original


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_macos_update_policy_preserves_original_when_replacement_fails(tmp_path, monkeypatch):
    path = tmp_path / "managed/desktop.plist"
    path.parent.mkdir()
    original = plistlib.dumps({"other": "preserved"})
    path.write_bytes(original)
    path.chmod(0o640)
    original_mode = path.stat().st_mode

    def denied(*args):
        raise PermissionError("replacement denied")

    # Filesystem replacement is the external boundary; serialization and temporary-file cleanup stay real.
    monkeypatch.setattr(policy["disable_macos_updates"].__globals__["os"], "replace", denied)
    with pytest.raises(PermissionError, match="replacement denied"):
        policy["disable_macos_updates"](path)
    assert path.read_bytes() == original
    assert path.stat().st_mode == original_mode
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("retained", [True, False])
def test_windows_update_policy_preserves_unrelated_values_and_checks_readback(
    monkeypatch, retained
):
    values = {"other": ("preserved", 1), "disableAutoUpdates": (0, 4)}
    opened = []

    class RegistryKey:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def create(root, path, reserved, access):
        opened.append((root, path, access))
        return RegistryKey()

    def write(key, name, reserved, kind, value):
        if retained:
            values[name] = (value, kind)

    # Windows registry is the external boundary; policy selection/write/readback remains real.
    registry = SimpleNamespace(
        HKEY_LOCAL_MACHINE="machine",
        KEY_SET_VALUE=2,
        KEY_QUERY_VALUE=1,
        KEY_WOW64_64KEY=256,
        REG_DWORD=4,
        CreateKeyEx=create,
        SetValueEx=write,
        QueryValueEx=lambda key, name: values[name],
    )
    monkeypatch.setitem(sys.modules, "winreg", registry)
    if retained:
        policy["disable_windows_updates"]()
        assert values["disableAutoUpdates"] == (1, registry.REG_DWORD)
    else:
        with pytest.raises(RuntimeError, match="not retained"):
            policy["disable_windows_updates"]()
    assert values["other"] == ("preserved", 1)
    assert opened == [(registry.HKEY_LOCAL_MACHINE, r"SOFTWARE\Policies\Claude", 259)]


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_update_policy_refuses_to_modify_non_ci_machines(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(RuntimeError, match="disposable GitHub Actions runner"):
        policy["main"]()
