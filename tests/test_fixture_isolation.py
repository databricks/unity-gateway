"""Fixture teardown must preserve the environment inherited by a pytest worker."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.owners import TestOwner


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("inherited", [None, "", "audit-inherited"], ids=["absent", "empty", "set"])
def test_bearer_fixture_restores_inherited_environment(inherited):
    tests_dir = Path(__file__).resolve().parent
    env = dict(os.environ)
    for name in ("UG_TEST_SHARD", "UG_TEST_SHARD_REPORT", "UG_QUARANTINE_FILE", "PYTEST_ADDOPTS"):
        env.pop(name, None)
    if inherited is None:
        env.pop("DATABRICKS_BEARER", None)
    else:
        env["DATABRICKS_BEARER"] = inherited
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, pytest, sys; "
            "before = os.environ.get('DATABRICKS_BEARER'); "
            "result = pytest.main(['-n', '0', '--reruns', '0', '-q', *sys.argv[1:]]); "
            "assert result == 0; "
            "assert os.environ.get('DATABRICKS_BEARER') == before, 'fixture leaked bearer state'",
            str(
                tests_dir / "test_databricks.py::TestApplyPatEnvironment::test_existing_bearer_wins"
            ),
            str(
                tests_dir
                / "test_databricks.py::TestApplyPatEnvironment::test_exports_bearer_for_use_pat_state"
            ),
        ],
        cwd=tests_dir.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("safe", [False, True], ids=["mixed-cleanup", "shared-stack"])
@pytest.mark.parametrize("target", ["FUTURE_TEST_SETTING", "attribute"])
def test_guard_detects_arbitrary_fixture_leaks(tmp_path, target, safe):
    tests_dir = Path(__file__).resolve().parent
    module = tmp_path / "test_guard_case.py"
    if target == "attribute":
        setup = (
            "target = types.ModuleType('ucode.fixture_audit_target')\n"
            "target.operation = lambda: None\n"
            "sys.modules[target.__name__] = target\n"
        )
        fixture = (
            "    monkeypatch.setattr(target, 'operation', Mock())\n    yield\n"
            if safe
            else "    with patch.object(target, 'operation'):\n        yield\n"
        )
        test = "    monkeypatch.setattr(target, 'operation', lambda: None)\n"
        expected = "mock attributes: ucode.fixture_audit_target.operation"
    else:
        setup = f"KEY = {target!r}\n"
        fixture = (
            "    monkeypatch.setenv(KEY, '')\n"
            "    monkeypatch.delenv(KEY)\n"
            "    yield\n"
            "    os.environ.pop(KEY, None)\n"
            if safe
            else "    original = os.environ.pop(KEY)\n    yield\n    os.environ[KEY] = original\n"
        )
        test = "    monkeypatch.setenv(KEY, 'audit-sensitive-replacement')\n"
        expected = f"environment keys: {target}"
    # Unit autouse fixtures initialize monkeypatch before a local fixture that omits it.
    module.write_text(
        "import os, sys, types, pytest\nfrom unittest.mock import Mock, patch\n"
        "@pytest.fixture(autouse=True)\ndef _shared_stack(monkeypatch):\n    pass\n"
        + setup
        + "@pytest.fixture(autouse=True)\n"
        + ("def outer(monkeypatch):\n" if safe else "def outer():\n")
        + fixture
        + "def test_replacement(monkeypatch):\n"
        + test,
        encoding="utf-8",
    )
    env = dict(os.environ)
    for name in ("UG_TEST_SHARD", "UG_TEST_SHARD_REPORT", "UG_QUARANTINE_FILE", "PYTEST_ADDOPTS"):
        env.pop(name, None)
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(tests_dir.parent), env.get("PYTHONPATH")])
    )
    if target != "attribute":
        env[target] = "audit-sensitive-original"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, pytest, sys; "
            "key = sys.argv[1]; before = os.environ.get(key); "
            "result = pytest.main(['-p', 'tests.fixture_isolation', '-n', '0', "
            "'--reruns', '0', '-q', sys.argv[2]]); "
            "from unittest.mock import NonCallableMock; "
            "actual = sys.modules['ucode.fixture_audit_target'].operation if key == 'attribute' else None; "
            f"assert (not isinstance(actual, NonCallableMock)) == {safe!r} if key == 'attribute' "
            f"else (os.environ.get(key) == before) == {safe!r}; "
            "sys.exit(result)",
            target,
            str(module),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = result.stdout + result.stderr
    assert result.returncode == (0 if safe else 1), output
    if not safe:
        assert expected in output
    assert "audit-sensitive-original" not in output
    assert "audit-sensitive-replacement" not in output


def _run_scope_journey(tmp_path, files):
    import textwrap

    for name, source in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding="utf-8")
    env = dict(os.environ)
    for name in (
        "UG_TEST_SHARD",
        "UG_TEST_SHARD_REPORT",
        "UG_QUARANTINE_FILE",
        "PYTEST_ADDOPTS",
        "SCOPE_LEAK_KEY",
    ):
        env.pop(name, None)
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(Path(__file__).resolve().parents[1]), env.get("PYTHONPATH")])
    )
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, pytest, sys; from unittest.mock import NonCallableMock; "
            "result=pytest.main(['-p','tests.fixture_isolation','-n','0','--reruns','0','-q','-rs',sys.argv[1]]); "
            "target=sys.modules.get('ucode.scope_probe'); "
            "print('FINAL_ENV_PRESENT=' + str('SCOPE_LEAK_KEY' in os.environ)); "
            "print('FINAL_MOCK_PRESENT=' + str(isinstance(getattr(target,'operation',None),NonCallableMock))); "
            "sys.exit(result)",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_guard_allows_nested_and_late_outer_fixtures(tmp_path):
    result = _run_scope_journey(
        tmp_path,
        {
            "probes/__init__.py": "",
            "probes/conftest.py": """
            import os, sys, types, pytest
            from unittest.mock import Mock
            target=types.ModuleType("ucode.scope_probe")
            sys.modules[target.__name__]=target
            def resource(scope):
                key="AUDIT_SCOPE_"+scope.upper()
                original=os.environ.get(key)
                old=getattr(target,scope,None)
                os.environ[key]=scope
                setattr(target,scope,Mock(return_value=scope))
                yield
                if original is None: os.environ.pop(key,None)
                else: os.environ[key]=original
                if old is None: delattr(target,scope)
                else: setattr(target,scope,old)
            @pytest.fixture(scope="session",autouse=True)
            def outer_session(): yield from resource("session")
            @pytest.fixture(scope="package",autouse=True)
            def outer_package(): yield from resource("package")
            @pytest.fixture(scope="module",autouse=True)
            def outer_module(): yield from resource("module")
            @pytest.fixture(scope="class",autouse=True)
            def outer_class(): yield from resource("class")
            @pytest.fixture(scope="module")
            def late(): yield from resource("late")
            @pytest.fixture(scope="module",params=["a","b"])
            def parameter(request): yield from resource("parameter")
        """,
            "probes/test_first.py": """
            import os,sys
            target=sys.modules["ucode.scope_probe"]
            class TestNested:
                def test_first(self,parameter):
                    for scope in ["session","package","module","class","parameter"]:
                        assert os.environ["AUDIT_SCOPE_"+scope.upper()]==getattr(target,scope)()==scope
                def test_late(self,parameter,request):
                    request.getfixturevalue("late")
                    assert os.environ["AUDIT_SCOPE_LATE"]==target.late()=="late"
        """,
            "probes/test_second.py": """
            import os,sys
            target=sys.modules["ucode.scope_probe"]
            class TestNext:
                def test_following(self):
                    assert "AUDIT_SCOPE_LATE" not in os.environ
                    for scope in ["session","package","module","class"]:
                        assert os.environ["AUDIT_SCOPE_"+scope.upper()]==getattr(target,scope)()==scope
        """,
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "5 passed" in result.stdout


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("scope", ["function", "module", "session"])
def test_guard_reports_scope_leaks_without_repairing_them(tmp_path, scope):
    result = _run_scope_journey(
        tmp_path,
        {
            "test_leak.py": f"""
        import os,sys,types,pytest
        from unittest.mock import Mock
        target=types.ModuleType("ucode.scope_probe")
        target.operation=lambda:None
        sys.modules[target.__name__]=target
        @pytest.fixture(scope={scope!r},autouse=True)
        def leaking():
            os.environ["SCOPE_LEAK_KEY"]="active"
            target.operation=Mock()
            yield
            os.environ["SCOPE_LEAK_KEY"]="left behind"
            target.operation=Mock()
        def test_first():
            assert os.environ["SCOPE_LEAK_KEY"]=="active"
        def test_second():
            assert os.environ["SCOPE_LEAK_KEY"]=="active"
    """
        },
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "2 passed" in output
    assert f"{scope} scope" in output
    if scope != "function":
        assert "function scope" not in output
    assert "environment keys: SCOPE_LEAK_KEY" in output
    assert "mock attributes: ucode.scope_probe.operation" in output
    assert "FINAL_ENV_PRESENT=True" in output
    assert "FINAL_MOCK_PRESENT=True" in output


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("outcome", ["fail", "skip", "marker"])
def test_guard_preserves_fixture_setup_failure_or_skip(tmp_path, outcome):
    if outcome == "marker":
        result = _run_scope_journey(
            tmp_path,
            {
                "test_marker.py": "import pytest\n@pytest.mark.skip(reason='expected setup outcome')\ndef test_unreachable(): assert False\n"
            },
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "1 skipped" in result.stdout
        return
    result = _run_scope_journey(
        tmp_path,
        {
            "test_setup.py": f"""
        import os,pytest
        @pytest.fixture(scope="module",autouse=True)
        def setup(request):
            os.environ["SCOPE_LEAK_KEY"]="active"
            request.addfinalizer(lambda:os.environ.pop("SCOPE_LEAK_KEY"))
            pytest.{outcome}("expected setup outcome")
        def test_unreachable():
            assert False
    """
        },
    )
    output = result.stdout + result.stderr
    assert result.returncode == (1 if outcome == "fail" else 0), output
    assert "expected setup outcome" in output
    assert "Fixture teardown leaked state" not in output
    assert "FINAL_ENV_PRESENT=False" in output
