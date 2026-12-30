from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import flaky_plan
from scripts.run_integration import (
    DESKTOP_APP_MODULES,
    HEADLESS_TEST_NODES,
    WINDOWS_UNSUPPORTED_NODES,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
COWORK_WORKFLOW = REPO_ROOT / ".github/workflows/cowork.yml"


def _entry(test_id: str, **extra) -> dict[str, object]:
    return {"test_id": test_id, "reason": "2/10 failed", "failing_lanes": []} | extra


def test_route_tests_splits_pytest_ids_by_suite():
    routed = flaky_plan.route_tests(
        [
            _entry("tests/test_cli.py::TestK::test_a"),
            _entry("tests/test_e2e.py::TestClaudeLaunch::test_launch[param]"),
            _entry("tests/test_e2e.py::TestGeminiAuthRecovery::test_r"),
            _entry("tests/test_e2e.py::test_plain_gateway_case"),
            _entry("tests/native_claude/test_mod.py::test_m"),
            _entry("tests/native_claude/test_cowork_display.py::test_d"),
            _entry("cowork::macos::databricks::file"),
            _entry("src/ucode/cli.py::not_a_test_id"),
        ],
        REPO_ROOT,
        collect=False,
    )
    assert routed["unit"] == ["tests/test_cli.py::TestK::test_a"]
    assert routed["e2e"] == {
        "claude": ["tests/test_e2e.py::TestClaudeLaunch::test_launch[param]"],
        "gemini": ["tests/test_e2e.py::TestGeminiAuthRecovery::test_r"],
        "gateway": ["tests/test_e2e.py::test_plain_gateway_case"],
    }
    assert routed["claude_mod"] == ["tests/native_claude/test_mod.py::test_m"]
    # test_cowork_display.py only runs on the managed-policy leg of ci.yml's claude-mod.
    assert routed["claude_mod_managed_only"] == [
        "tests/native_claude/test_cowork_display.py::test_d"
    ]
    # An id whose suite no lane can be derived from is unrouted, never mis-routed.
    assert routed["unrouted"] == ["src/ucode/cli.py::not_a_test_id"]
    assert routed["cowork"] == ["cowork::macos::databricks::file"]


@pytest.mark.parametrize(
    ("test_id", "group"),
    [
        ("tests/test_e2e.py::TestClaudeLaunch::test_a", "claude"),
        ("tests/test_e2e.py::TestConfigureSubset::test_a", "claude"),
        ("tests/test_e2e.py::TestCodexLaunch::test_a", "codex"),
        ("tests/test_e2e.py::TestGeminiLaunch::test_a", "gemini"),
        ("tests/test_e2e.py::TestGeminiFreshInstall::test_a", "gemini"),
        ("tests/test_e2e.py::TestOpencodeLaunch::test_a", "opencode"),
        ("tests/test_e2e.py::TestCopilotLaunch::test_a", "copilot"),
        ("tests/test_e2e.py::TestPiLaunch::test_a", "pi"),
        ("tests/test_e2e.py::test_no_class", "gateway"),
        ("tests/test_e2e.py::TestUnknownLaunchClass::test_a", "gateway"),
    ],
)  # fmt: skip
def test_e2e_groups_follow_ci_ymls_launch_lanes(test_id, group):
    assert flaky_plan.e2e_group(test_id)[0] == group
    # The npm package matches the lane ci.yml's e2e-shards installs for that group.
    assert (
        flaky_plan.e2e_group(test_id)[2]
        == {
            "claude": "@anthropic-ai/claude-code",
            "codex": "@openai/codex",
            "gemini": "@google/gemini-cli",
            "opencode": "opencode-ai@1",
            "copilot": "@github/copilot@1.0.106",
            "pi": "@earendil-works/pi-coding-agent",
            "gateway": "",
        }[group]
    )


# --- Marker expressions and the integration lane routing -----------------------------------


@pytest.mark.parametrize(
    ("expression", "markers", "expected"),
    [
        ("live and smoke and claude", {"live", "smoke", "claude"}, True),
        ("live and not smoke and claude", {"live", "smoke", "claude"}, False),
        ("(managed_fixture or workspace_switch) and codex", {"workspace_switch", "codex"}, True),
        ("not (anthropic_mps or codex_relay)", {"live", "claude"}, True),
        ("live and claude and not smoke and not anthropic_mps and not codex_relay "
         "and not codex_smart_routing and not advisory",
         {"advisory", "live", "claude"}, False),
    ],
)  # fmt: skip
def test_evaluate_marker_matches_pytest_m_semantics(expression, markers, expected):
    assert flaky_plan.evaluate_marker(expression, markers) is expected


def _markers_for(module, node, markers):
    return {f"tests/integration/{module}::{node}": set(markers)}


def test_route_integration_maps_each_lane_that_selects_the_id():
    markers = _markers_for(
        "test_ug_claude_launch.py",
        "test_a[param]",
        {"live", "claude", "smoke"},
    )
    # A live+smoke+claude case runs in the smoke lane on both OSes; only the one headless
    # node also runs in the Windows headless lane.
    legs = flaky_plan.route_integration(
        "tests/integration/test_ug_claude_launch.py::test_a[param]", markers
    )
    assert legs == {"smoke-claude": ["ubuntu-22.04", "windows-latest"]}


def test_route_integration_excludes_smoke_cases_from_full_lanes():
    markers = _markers_for("test_ug_x.py", "test_b", {"live", "claude"})
    legs = flaky_plan.route_integration("tests/integration/test_ug_x.py::test_b", markers)
    assert legs == {"full-claude": ["ubuntu-22.04", "windows-latest"]}


def test_route_integration_routes_managed_and_staging_markers():
    staging = flaky_plan.route_integration(
        "tests/integration/test_ug_x.py::test_c",
        _markers_for("test_ug_x.py", "test_c", {"anthropic_mps", "claude", "managed_fixture"}),
    )
    assert staging == {"anthropic-mps-claude": ["ubuntu-22.04", "windows-latest"]}
    managed = flaky_plan.route_integration(
        "tests/integration/test_ug_x.py::test_d",
        _markers_for("test_ug_x.py", "test_d", {"managed_fixture", "codex"}),
    )
    # Without the opencode marker the self-managed OpenCode lane stays out.
    assert managed == {"managed-codex": ["ubuntu-22.04"]}


def test_route_integration_respects_windows_deselection_and_desktop_modules():
    # A node the Windows lanes deselect runs only on Linux, and the deselect entry
    # covers its parametrized children.
    node = next(iter(WINDOWS_UNSUPPORTED_NODES))
    module, tail = node.split("::", 1)
    legs = flaky_plan.route_integration(
        f"tests/integration/{module}::{tail}[p]",
        _markers_for(module, f"{tail}[p]", {"live", "codex", "codex_smart_routing"}),
    )
    assert all("windows-latest" not in os_names for os_names in legs.values())
    # Desktop-app journeys run only in the desktop lanes.
    desktop = next(iter(DESKTOP_APP_MODULES))
    legs = flaky_plan.route_integration(
        f"tests/integration/{desktop}::test_m",
        _markers_for(desktop, "test_m", {"managed_fixture", "macos_desktop", "codex", "live"}),
    )
    assert legs == {"codex-desktop-macos": ["macos-latest"]}


def test_copilot_app_quarantine_routes_to_both_desktop_legs(tmp_path):
    test_id = (
        "tests/integration/test_ug_copilot_app.py::"
        "test_ug_configure_copilot_app_adds_databricks_models"
    )
    missing_id = "tests/integration/test_ug_copilot_app.py::test_missing"
    cli_id = "tests/integration/test_ug_copilot_headless.py::test_ug_copilot_headless_completes_file_task"
    entries, plan, _ = _run_plan(tmp_path, [_entry(test_id), _entry(missing_id), _entry(cli_id)])
    summary = json.loads((plan / "plan.json").read_text())
    assert summary["integration"] == {"copilot-app": [test_id], "copilot": [cli_id]}
    assert summary["unrouted"] == [missing_id]
    all_legs = json.loads(entries["integration_matrix"])
    matrix = [leg for leg in all_legs if leg["lane"] == "copilot-app"]
    cli_legs = [leg for leg in all_legs if leg["lane"] == "copilot"]
    assert cli_legs and all(not leg["desktop_app"] for leg in cli_legs)
    assert all(leg["desktop_app"] for leg in matrix)
    assert {(leg["lane"], leg["os"], leg["app_asset"]) for leg in matrix} == {
        ("copilot-app", "macos-latest", "GitHub-Copilot-darwin-arm64.zip"),
        ("copilot-app", "windows-latest", "GitHub-Copilot-windows-x64-setup.exe"),
    }
    for leg in matrix:
        assert (plan / leg["ids_file"]).read_text() == f"{test_id}\n"


def test_copilot_app_assets_mirror_integration_yml_legs():
    lane = next(item for item in flaky_plan.LIVE_LANES if item["id"] == "copilot-app")
    legs = _integration_job_legs(_integration_yml_jobs()["copilot-app"])
    assert lane["app_asset"] == {leg["os"]: leg["app_asset"] for leg in legs}


def test_route_integration_headless_node_runs_in_the_headless_lane():
    node = f"tests/integration/{HEADLESS_TEST_NODES['claude']}"
    module, tail = HEADLESS_TEST_NODES["claude"].split("::", 1)
    legs = flaky_plan.route_integration(
        node, _markers_for(module, tail, {"live", "smoke", "claude"})
    )
    assert "headless-windows" in legs
    assert legs["headless-windows"] == ["windows-latest"]


def test_route_integration_installation_windows_only_runs_test_installation_module():
    legs = flaky_plan.route_integration(
        "tests/integration/test_ug_x.py::test_i",
        _markers_for("test_ug_x.py", "test_i", {"installation"}),
    )
    assert legs == {"installation": ["ubuntu-22.04"]}
    legs = flaky_plan.route_integration(
        "tests/integration/test_installation.py::test_i",
        _markers_for("test_installation.py", "test_i", {"installation"}),
    )
    assert legs == {"installation": ["ubuntu-22.04"], "installation-windows": ["windows-latest"]}


def test_route_integration_without_collected_markers_routes_nowhere():
    assert flaky_plan.route_integration("tests/integration/test_ug_x.py::test_z", {}) == {}


def test_collect_markers_keeps_the_rest_of_the_suite_when_one_module_fails(tmp_path, capsys):
    """One module that fails to collect must not cost every other lane its run: its ids
    are missing from the dump (so they route nowhere and fail flaky-unrouted), and the
    other modules' markers are still returned."""
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_good.py").write_text(
        "import pytest\n\n\n@pytest.mark.smoke\ndef test_ok():\n    pass\n"
    )
    (suite / "test_broken.py").write_text("raise ImportError('broken on purpose')\n")
    markers = flaky_plan.collect_markers(
        REPO_ROOT, tmp_path / "dump.jsonl", ["--rootdir", str(suite), str(suite)]
    )
    assert [markers[node] for node in markers if node.endswith("test_good.py::test_ok")] == [
        {"smoke"}
    ]
    assert not any("test_broken.py" in node for node in markers)
    assert "marker collection failed" in capsys.readouterr().err


def test_main_collects_markers_and_writes_integration_and_cuj_id_files(tmp_path):
    """The one end-to-end case against the real suites: the planner collects markers
    exactly the way the lanes collect, and routes two known ids to the lanes that run
    them today. Every other planner test skips collection."""
    installation_id = (
        "tests/integration/test_installation.py::test_ug_installed_wheel_exposes_help_and_version"
    )
    cuj_id = "tests/e2e_cuj/test_cuj3_mcp.py::TestMcpRegistration::test_mcp_list_reports_managed_fixture_servers"
    entries, plan_dir, _stdout = _run_plan(tmp_path, [_entry(installation_id), _entry(cuj_id)])
    assert (plan_dir / "installation-ids.txt").read_text() == f"{installation_id}\n"
    assert (plan_dir / "installation-windows-ids.txt").read_text() == f"{installation_id}\n"
    assert entries["installation_count"] == "1"
    plan = json.loads((plan_dir / "plan.json").read_text())
    assert plan["integration"] == {
        "installation": [installation_id],
        "installation-windows": [installation_id],
    }
    assert (plan_dir / "cuj-test_cuj3_mcp.py-ids.txt").read_text() == f"{cuj_id}\n"
    assert entries["cuj_count"] == "1"


def test_main_writes_one_id_file_per_lane_os_leg(tmp_path, monkeypatch):
    """A lane's OS legs deselect different ids, so each leg reads only the ids routed to
    its OS: a Linux-only id must not run, and record a bogus failure, on the Windows leg."""
    linux_only = "tests/integration/test_ug_x.py::test_linux_only"
    both = "tests/integration/test_ug_x.py::test_both"
    desktop = "tests/integration/test_ug_x.py::test_desktop"
    legs = {
        linux_only: {"smoke-codex": [flaky_plan.UBUNTU]},
        both: {"smoke-codex": [flaky_plan.UBUNTU, flaky_plan.WINDOWS]},
        desktop: {"codex-desktop-windows": [flaky_plan.WINDOWS]},
    }
    monkeypatch.setattr(flaky_plan, "route_integration", lambda test_id, _markers: legs[test_id])
    output = tmp_path / "github-output"
    output.write_text("")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    listing = tmp_path / "quarantine.json"
    listing.write_text(json.dumps({"tests": [_entry(linux_only), _entry(both), _entry(desktop)]}))
    plan_dir = tmp_path / "plan"
    assert flaky_plan.main([str(listing), "--plan-dir", str(plan_dir), "--no-collect"]) == 0
    entries = dict(re.findall(r"(?ms)^([a-z0-9_]+)<<EOF\n(.*?)\nEOF$", output.read_text()))

    assert (plan_dir / "smoke-codex-ubuntu-ids.txt").read_text() == f"{both}\n{linux_only}\n"
    assert (plan_dir / "smoke-codex-windows-ids.txt").read_text() == f"{both}\n"
    assert {leg["os"]: leg["ids_file"] for leg in json.loads(entries["integration_matrix"])} == {
        flaky_plan.UBUNTU: "smoke-codex-ubuntu-ids.txt",
        flaky_plan.WINDOWS: "smoke-codex-windows-ids.txt",
    }
    assert json.loads(entries["codex_desktop_matrix"]) == [
        {
            "lane": "codex-desktop-windows",
            "os": flaky_plan.WINDOWS,
            "ids_file": "codex-desktop-windows-windows-ids.txt",
        }
    ]
    assert (plan_dir / "codex-desktop-windows-windows-ids.txt").read_text() == f"{desktop}\n"


@pytest.mark.parametrize(
    "test_id",
    [
        "cowork::macos::databricks-renamed::file",
        # The GPT leg carries only the file check.
        "cowork::macos::databricks-gpt::mcp",
        "cowork::windows::anthropic-relay::routing",
        "cowork::staging::anthropic::nope",
    ],
)
def test_route_tests_reports_unknown_cowork_ids_as_unrouted(test_id):
    routed = flaky_plan.route_tests([_entry(test_id)], REPO_ROOT, collect=False)
    assert routed["unrouted"] == [test_id]
    assert routed["cowork"] == []


# --- Cowork legs ------------------------------------------------------------------------------


def test_cowork_legs_keep_only_legs_with_a_quarantined_check():
    legs = flaky_plan.cowork_legs(
        [
            "cowork::windows::anthropic-relay::mcp",
            "cowork::macos::databricks-oss::file",
            "cowork::staging::anthropic::inference-skill",
        ]
    )
    assert [source["id"] for source in legs["windows"]] == ["anthropic-relay"]
    assert [source["id"] for source in legs["macos"]] == ["databricks-oss"]
    assert [check["id"] for check in legs["staging"]] == ["inference-skill"]
    # A leg keeps its full check set: the checks share one configured Desktop session.
    assert legs["macos"][0]["checks"] == ["file"]


def test_cowork_legs_empty_when_nothing_is_quarantined():
    assert flaky_plan.cowork_legs([]) == {"windows": [], "macos": [], "staging": []}


# --- The planner's outputs and id files ------------------------------------------------------


def _parse_outputs(output):
    return dict(re.findall(r"(?ms)^([a-z0-9_]+)<<EOF\n(.*?)\nEOF$", output.read_text()))


def _run_plan(tmp_path, tests):
    listing = tmp_path / "quarantine.json"
    listing.write_text(json.dumps({"tests": tests}))
    output = tmp_path / "github-output"
    output.write_text("")
    plan_dir = tmp_path / "plan"
    result = subprocess.run(
        [sys.executable, "scripts/flaky_plan.py", str(listing), "--plan-dir", str(plan_dir)],
        capture_output=True, text=True, cwd=REPO_ROOT, check=False, timeout=120,
        env={**os.environ, "GITHUB_OUTPUT": str(output)},
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    return _parse_outputs(output), plan_dir, result.stdout


def test_main_writes_lane_outputs_and_id_files(tmp_path):
    entries, plan_dir, stdout = _run_plan(
        tmp_path,
        [
            _entry("tests/test_cli.py::test_a"),
            _entry("tests/test_e2e.py::TestPiLaunch::test_b"),
            _entry("cowork::macos::databricks-gpt::file"),
            _entry("cowork::staging::anthropic::mcp"),
        ],
    )
    assert json.loads(entries["unit_matrix"]) == ["ubuntu-latest", "windows-latest"]
    assert entries["unit_count"] == "1"
    assert json.loads(entries["e2e_matrix"]) == [
        {"os": "ubuntu-latest", "group": "pi", "agent": "pi", "package": "@earendil-works/pi-coding-agent"},
        {"os": "windows-latest", "group": "pi", "agent": "pi", "package": "@earendil-works/pi-coding-agent"},
    ]  # fmt: skip
    macos = json.loads(entries["cowork_macos_matrix"])
    assert [source["id"] for source in macos] == ["databricks-gpt"]
    assert json.loads(entries["cowork_staging_matrix"]) == [
        {"id": "mcp", "name": "MCP web search", "task": "mcp", "task_name": "MCP web search"}
    ]
    assert (plan_dir / "unit-ids.txt").read_text() == "tests/test_cli.py::test_a\n"
    assert (plan_dir / "e2e-pi-ids.txt").read_text() == "tests/test_e2e.py::TestPiLaunch::test_b\n"
    # The claude-mod id files exist even when the lane is skipped, so the workflow
    # never downloads a file that was never written.
    assert (plan_dir / "claude-mod-managed-ids.txt").read_text() == ""
    assert "unrouted=0" in stdout


def test_main_with_an_empty_list_skips_every_lane(tmp_path):
    entries, plan_dir, _stdout = _run_plan(tmp_path, [])
    for name in (
        "unit",
        "e2e",
        "claude_mod",
        "cowork_windows",
        "cowork_macos",
        "cowork_staging",
        "integration",
        "managed",
        "managed_opencode",
        "codex_desktop",
        "headless",
        "installation",
        "installation_windows",
        "cuj",
    ):
        assert entries[f"{name}_count"] == "0", name
    assert json.loads(entries["unit_matrix"]) == []
    assert json.loads(entries["cowork_windows_matrix"]) == []
    assert json.loads(entries["integration_matrix"]) == []


def test_main_reports_an_id_no_lane_runs_without_failing_the_plan(tmp_path, monkeypatch):
    # The workflow's flaky-unrouted job fails the run on unrouted_count; a nonzero exit
    # here would skip the recovery lanes of every other quarantined test.
    listing = tmp_path / "quarantine.json"
    listing.write_text(json.dumps({"tests": [_entry("src/nowhere.py::test_ghost")]}))
    output = tmp_path / "github-output"
    output.write_text("")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    result = subprocess.run(
        [sys.executable, "scripts/flaky_plan.py", str(listing),
         "--plan-dir", str(tmp_path / "plan")],
        capture_output=True, text=True, cwd=REPO_ROOT, check=False,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    assert "::error::No lane runs quarantined test src/nowhere.py::test_ghost" in result.stdout
    outputs = output.read_text()
    assert "unrouted_count<<EOF\n1\nEOF\n" in outputs
    assert 'unrouted<<EOF\n["src/nowhere.py::test_ghost"]\nEOF\n' in outputs


def test_main_fails_loudly_without_a_list(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "github-output"))
    result = subprocess.run(
        [sys.executable, "scripts/flaky_plan.py", str(tmp_path / "absent.json"),
         "--plan-dir", str(tmp_path / "plan")],
        capture_output=True, text=True, cwd=REPO_ROOT, check=False,
    )  # fmt: skip
    assert result.returncode != 0
    assert "cannot read the quarantine list" in result.stderr


# --- The Cowork leg tables mirror cowork.yml's input defaults -------------------------------


def _cowork_default(name: str) -> list[dict[str, object]]:
    match = re.search(
        rf"(?m)^      {name}:\n(?:        .+\n)*?        default: (.+)$",
        COWORK_WORKFLOW.read_text(),
    )
    assert match is not None, name
    return json.loads(match.group(1).strip("'"))


@pytest.mark.parametrize(
    ("input_name", "table"),
    [
        ("windows_sources", flaky_plan.COWORK_WINDOWS_SOURCES),
        ("macos_sources", flaky_plan.COWORK_MACOS_SOURCES),
        ("staging_checks", flaky_plan.COWORK_STAGING_CHECKS),
    ],
)  # fmt: skip
def test_cowork_tables_mirror_the_shared_workflow_defaults(input_name, table):
    """The planner's leg tables must stay in lockstep with cowork.yml's input defaults:
    a leg missing here never runs its quarantined checks, and a leg added there without
    a table entry is invisible to the Scheduled Flaky Test Runs workflow."""
    assert _cowork_default(input_name) == table


def test_cowork_windows_check_ids_mirror_the_shared_workflow():
    """cowork_check_ids hard-codes the Windows leg's checks and its Databricks-only routing
    check; a rename in cowork.yml would otherwise quietly mark valid rows unrouted."""
    workflow = COWORK_WORKFLOW.read_text()
    job = re.search(r"(?ms)^  cowork-inference-windows:\n(.*?)(?=^  \S)", workflow)
    assert job is not None
    ids_block = re.search(
        r"(?m)^      COWORK_QUARANTINE_IDS: >-\n((?:        .+\n)+)", job.group(1)
    )
    assert ids_block is not None
    checks = re.findall(
        r"(?m)^        [a-z-]+=cowork::windows::\$\{\{ matrix\.source\.id \}\}::([a-z-]+)$",
        ids_block.group(1),
    )
    routing = re.search(
        r"(?m)^      - name: Assert Cowork Smart Routing on then off\n        if: (.+)$",
        job.group(1),
    )
    assert routing is not None
    databricks_only = "matrix.source.id == 'databricks'" in routing.group(1)
    expected = {
        f"cowork::windows::{source['id']}::{check}"
        for source in flaky_plan.COWORK_WINDOWS_SOURCES
        for check in checks
        if check != "routing" or not databricks_only or source["id"] == "databricks"
    }
    planned = {
        test_id
        for test_id in flaky_plan.cowork_check_ids()
        if test_id.startswith("cowork::windows::")
    }
    assert planned == expected


def _integration_job_legs(job: str) -> list[dict[str, str]]:
    """The (os, agent, smart_routing) legs one integration.yml job body runs."""
    runs_on = re.search(r"(?m)^    runs-on: (\S+)$", job)
    literal_os = runs_on.group(1) if runs_on and not runs_on.group(1).startswith("$") else ""
    if not literal_os and "      labels: linux-ubuntu-latest\n" in job:
        literal_os = flaky_plan.UBUNTU
    include = re.search(r"(?ms)^        include:\n(.*?)(?=^    \S)", job)
    if include:
        legs = [
            dict(re.findall(r"(?m)^\s+([a-z_]+): (.+)$", "  " + item))
            for item in re.split(r"(?m)^          - ", include.group(1))[1:]
        ]
    else:
        oses = re.search(r"(?m)^        os: \[(.+)\]$", job)
        agents = re.search(r"(?m)^        agent: \[(.+)\]$", job)
        legs = [
            {"os": os_name.strip(), "agent": agent.strip()}
            for os_name in (oses.group(1).split(",") if oses else [""])
            for agent in (agents.group(1).split(",") if agents else [""])
        ]
    for leg in legs:
        leg.setdefault("os", "")
        leg["os"] = leg["os"] or literal_os
    return legs


# lane id -> (integration.yml job, matrix agent, smart_routing) for every planner lane.
_LANE_JOBS = {
    "smoke-claude": [("smoke", "claude", False)],
    "smoke-codex": [("smoke", "codex", False)],
    "full-claude": [("full", "claude", False)],
    "full-codex": [("full", "codex", False), ("full-codex-windows", "codex", False)],
    "full-codex-smart": [("full", "codex", True)],
    "codex-relay": [("codex-relay", "", False)],
    "anthropic-mps-claude": [("anthropic-mps", "", False)],
    "anthropic-mps-copilot": [("anthropic-mps-copilot", "", False)],
    "antigravity": [("antigravity", "", False)],
    "opencode": [("opencode", "", False)],
    "copilot": [("copilot", "", False)],
    "copilot-app": [("copilot-app", "", False)],
    "vscode": [("vscode", "", False)],
    "managed-claude": [("managed", "claude", False)],
    "managed-codex": [("managed", "codex", False)],
    "managed-smart": [("managed-smart", "", False)],
    "managed-opencode": [("managed-opencode", "", False)],
    "codex-desktop-macos": [("codex-desktop-macos", "", False)],
    "codex-desktop-windows": [("codex-desktop-windows", "", False)],
    "headless-windows": [("headless-windows", "", False)],
    "installation": [("installation", "", False)],
    "installation-windows": [("installation-windows", "", False)],
}


def _integration_yml_jobs() -> dict[str, str]:
    source = (REPO_ROOT / ".github/workflows/integration.yml").read_text()
    body = source.split("\njobs:\n", 1)[1]
    return dict(re.findall(r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)", body))


@pytest.mark.parametrize("lane", flaky_plan.ALL_INTEGRATION_LANES, ids=lambda lane: lane["id"])
def test_integration_lanes_mirror_integration_yml_legs(lane):
    """The planner's OS lists, protected-runner flags and Codex pins are hand copies of
    integration.yml: an id routed to a leg the lane no longer runs would record no
    evidence (or run on the wrong runner or Codex), so each lane must match its jobs."""
    jobs = _integration_yml_jobs()
    oses: set[str] = set()
    for job_name, agent, smart in _LANE_JOBS[lane["id"]]:
        job = jobs[job_name]
        legs = [
            leg
            for leg in _integration_job_legs(job)
            if (not agent or leg.get("agent", agent) == agent)
            and (leg.get("smart_routing") == "true") == smart
        ]
        assert legs, (lane["id"], job_name)
        oses.update(leg["os"] for leg in legs)
        protected = "      group: databricks-protected-runner-group\n" in job
        assert protected == bool(lane.get("protected")), (lane["id"], job_name)
        codex = re.search(r"(?m)^      CODEX_VERSION: (.+)$", job)
        expected = ""
        if codex:
            pin = re.search(r"matrix\.smart_routing && '([\d.]+)'", codex.group(1))
            if pin:
                expected = pin.group(1) if smart else ""
            elif re.fullmatch(r"'[\d.]+'", codex.group(1)):
                expected = codex.group(1).strip("'")
        assert lane.get("codex_version", "") == expected, (lane["id"], job_name)
    assert oses == set(lane["os"]), lane["id"]


def test_cuj_codex_pins_mirror_integration_yml():
    codex = re.search(r"(?m)^      CODEX_VERSION: (.+)$", _integration_yml_jobs()["dedicated-cuj"])
    assert codex is not None
    assert set(re.findall(r"matrix\.test == '([^']+)'", codex.group(1))) == (
        flaky_plan.CUJ_CODEX_0171
    )
    assert "&& '0.171.0' ||" in codex.group(1)


def test_integration_lanes_mirror_integration_yml_markers():
    """Every marker-selected lane the planner routes to keeps integration.yml's own
    expression — the matrix agent token inlined — so a marker edit there without a
    matching planner edit fails here. The installation lanes select with a runner
    flag (`--installation-only`), not a marker, so they are out of scope."""
    workflow = (REPO_ROOT / ".github/workflows/integration.yml").read_text()
    for lane in (
        flaky_plan.LIVE_LANES
        + flaky_plan.MANAGED_LANES
        + [
            flaky_plan.MANAGED_OPENCODE_LANE,
            *flaky_plan.DESKTOP_LANES,
        ]
    ):
        marker = lane["marker"]
        if lane.get("agent"):
            # Lanes with an agent matrix inline the token; single-agent lanes
            # hardcode their agent in TEST_MARKER.
            templated = re.sub(rf"\b{lane['agent']}\b", "${{ matrix.agent }}", marker)
            if lane["id"] == "full-codex-smart":
                # The full lane derives its smart-routing arm from the matrix flag.
                templated = templated.replace(
                    "and codex_smart_routing",
                    "and ${{ matrix.smart_routing && 'codex_smart_routing' || 'not codex_smart_routing' }}",
                )
            marker = templated if templated in workflow else marker
        assert marker in workflow, (lane["id"], marker)


# --- Build pins hand-copied from ci.yml / integration.yml ---------------------------------


def _workflow_jobs(name: str) -> dict[str, str]:
    source = (REPO_ROOT / ".github/workflows" / name).read_text()
    body = source.split("\njobs:\n", 1)[1]
    return dict(re.findall(r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)", body))


def _job_env(job: str, key: str) -> str:
    match = re.search(rf"(?m)^      {key}: (.+)$", job)
    assert match is not None, key
    return match.group(1)


def test_ci_and_flaky_pi_lanes_retain_all_pi_diagnostics():
    for workflow, job_name in (
        ("ci.yml", "e2e-shards"),
        ("scheduled-flaky-tests.yml", "flaky-e2e"),
    ):
        job = _workflow_jobs(workflow)[job_name]
        upload = job.split("- name: Upload Pi launch diagnostics", 1)[1].split("\n      - ", 1)[0]
        assert "path: ${{ runner.temp }}/pi-launch-diagnostics*.jsonl" in upload
        assert "always() && matrix.group == 'pi'" in upload


def test_codex_desktop_app_pins_mirror_integration_yml():
    """Recovery must drive the same ChatGPT build the integration lanes pin, or a bump
    there silently moves the quarantined desktop ids onto a different app."""
    integration = _integration_yml_jobs()
    flaky = _workflow_jobs("scheduled-flaky-tests.yml")["flaky-codex-desktop"]
    for key in ("CHATGPT_APP_VERSION", "CHATGPT_APP_SHA256"):
        windows = _job_env(integration["codex-desktop-windows"], key)
        macos = _job_env(integration["codex-desktop-macos"], key)
        expected = f"${{{{ matrix.os == 'windows-latest' && '{windows}' || '{macos}' }}}}"
        assert _job_env(flaky, key) == expected, key


def _matrix_include(job: str) -> str:
    match = re.search(r"(?ms)^        include:\n(.*?)^    env:\n", job)
    assert match is not None
    return match.group(1)


def test_claude_mod_legs_mirror_ci_yml():
    """The recovery claude-mod legs (Claude versions, OS, managed policy) match ci.yml's."""
    ci = _workflow_jobs("ci.yml")["claude-mod"]
    flaky = _workflow_jobs("scheduled-flaky-tests.yml")["flaky-claude-mod"]
    assert _matrix_include(flaky) == _matrix_include(ci)
    for job, name in ((ci, "Validate and test"), (flaky, "quarantined native Claude tests")):
        native_step = job.split(name, 1)[1].split("\n      - ", 1)[0]
        assert "MANAGED_POLICY: ${{ matrix.managed-policy }}" in native_step


def test_e2e_classes_mirror_ci_yml_e2e_shards():
    """Each E2E_CLASSES entry keeps the group and npm package ci.yml's e2e-shards installs
    for that class, so a recovery run launches the same agent CLI."""
    shards = _workflow_jobs("ci.yml")["e2e-shards"]
    legs = [
        dict(re.findall(r"(?m)^\s+([a-z_]+): (.+)$", "  " + item))
        for item in re.split(r"(?m)^          - ", _matrix_include(shards))[1:]
    ]
    expected: dict[str, tuple[str, str]] = {}
    for leg in legs:
        if "keyword" not in leg or leg["group"] == "gateway":
            continue
        for test_class in leg["keyword"].split(" or "):
            expected[test_class.strip()] = (leg["group"], leg["package"].strip("'"))
    assert expected == flaky_plan.E2E_CLASSES
