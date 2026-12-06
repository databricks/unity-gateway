"""Credential-free launch shards must distinguish an empty slice from a bad selection."""

import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import conftest, live_shard
from tests.owners import TestOwner

ROOT = Path(__file__).resolve().parents[1]
TARGET = "tests/test_e2e.py::TestOpencodeLaunch"
LANE = "launch-opencode"


def run_launch_shard(directory, spec, extra=(), *, report=True):
    directory.mkdir()
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("UG_TEST_SHARD", "UG_E2E_SHARD"))
        and key not in {"PYTEST_ADDOPTS", "UG_QUARANTINE_FILE"}
    }
    environment.update(UCODE_TEST_WORKSPACE="", DATABRICKS_BEARER="")
    if spec:
        environment.update(UG_E2E_SHARD=spec, UG_E2E_SHARD_LANE=LANE)
    if report:
        environment["UG_E2E_SHARD_REPORT"] = str(directory / "e2e-shard-report.json")
    # Use the real Windows plan on every host; only the runner OS boundary is controlled.
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from tests import shard; shard.runner_os = lambda: 'Windows'; "
            "import pytest; raise SystemExit(pytest.main())",
            TARGET,
            "-o",
            "addopts=",
            "-n",
            "0",
            "--reruns",
            "0",
            "-q",
            f"--junitxml={directory / 'junit.xml'}",
            *extra,
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


@pytest.fixture
def empty_launch_shard(tmp_path):
    result = run_launch_shard(tmp_path / "collection", "", ("--collect-only",))
    assert result.returncode == 0, result.stdout + result.stderr
    items = [
        SimpleNamespace(nodeid=line)
        for line in result.stdout.splitlines()
        if line.startswith(f"{TARGET}::")
    ]
    assert items
    total = live_shard.lane_times(LANE, "Windows")["shards"]
    for index in range(1, total + 1):
        spec = f"{index}/{total}"
        kept, _, _ = live_shard.plan_items(LANE, spec, items, "Windows")
        if not kept:
            return spec
    pytest.fail("The credential-free launch collection has no empty shard")


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_credential_free_launch_shards_cover_the_skipped_cases_once(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k no_such_case")
    owned = []
    empty = []
    collected = []
    total = live_shard.lane_times(LANE, "Windows")["shards"]
    for index in range(1, total + 1):
        directory = tmp_path / f"shard{index}"
        result = run_launch_shard(directory, f"{index}/{total}")
        assert result.returncode == 0, result.stdout + result.stderr
        report = directory / "e2e-shard-report.json"
        junit = directory / "junit.xml"
        data = json.loads(report.read_text())
        collected.append(sum(data["files"].values()))
        owned.extend(data["owned"])
        if not data["owned"]:
            empty.append(index)
        live_shard.verify_shard(str(report), str(junit))
        assert all(
            case.find("skipped") is not None for case in ElementTree.parse(junit).iter("testcase")
        )
    assert empty and len(set(collected)) == 1
    assert len(owned) == len(set(owned)) == collected[0]
    proof = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/live_shard_times.py"),
            "--launch",
            str(tmp_path),
            str(tmp_path / "times.json"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proof.returncode == 0, proof.stdout + proof.stderr


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize(
    "workspace, files",
    [("https://workspace.example", {"tests/test_e2e.py": 1}), ("", {})],
    ids=["configured-workspace", "zero-original-collection"],
)
def test_unexpected_empty_launch_collection_still_fails(tmp_path, monkeypatch, workspace, files):
    report = tmp_path / "shard-report.json"
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", workspace)
    monkeypatch.setenv("UG_E2E_SHARD_REPORT", str(report))
    monkeypatch.setattr(conftest, "_launch_shard_report", {"files": files, "owned": []})
    session = SimpleNamespace(
        exitstatus=pytest.ExitCode.NO_TESTS_COLLECTED,
        config=SimpleNamespace(option=SimpleNamespace(keyword="", markexpr="")),
    )
    conftest.pytest_sessionfinish(session, session.exitstatus)
    assert session.exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED
    assert json.loads(report.read_text())["owned"] == []


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("extra", [("-k", "no_such_case"), ("-m", "no_such_marker")])
def test_empty_launch_shard_does_not_hide_bad_filters(tmp_path, empty_launch_shard, extra):
    result = run_launch_shard(tmp_path / "shard", empty_launch_shard, extra=extra)
    assert result.returncode == pytest.ExitCode.NO_TESTS_COLLECTED, result.stdout + result.stderr


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("sharded, report", [(False, True), (True, False)])
def test_empty_selection_without_a_shard_report_still_fails(
    tmp_path, empty_launch_shard, sharded, report
):
    extra = () if sharded else ("-k", "no_such_case")
    result = run_launch_shard(
        tmp_path / "shard", empty_launch_shard if sharded else "", extra, report=report
    )
    assert result.returncode == pytest.ExitCode.NO_TESTS_COLLECTED, result.stdout + result.stderr
