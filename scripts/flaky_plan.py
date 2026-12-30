"""Plan the Scheduled Flaky Test Runs workflow from the active quarantine list.

The workflow's fetch job writes quarantine.json (test ids plus each row's failing lanes);
this script turns it into the workflow's inputs: the pytest node ids each suite lane
runs and, for the Cowork desktop lanes, the matrix legs with at least one quarantined
check. A Cowork leg keeps its full check set — a leg's checks share one configured
Desktop session whose journeys depend on each other — and cowork.yml's strict mode runs
only the quarantined checks plus the journeys they depend on, the quarantined ones without
continue-on-error, so their failures are real step failures.

Suite routing mirrors the lane that normally runs each id (docs/flaky-test-quarantine.md):
unit tests and the Claude mod suite on their ci.yml legs, tests/test_e2e.py launch tests
on the agent lane their class belongs to, and Cowork checks on the leg (platform, source)
that carries them. Integration and CUJ ids are routed by collection: the planner loads
every node's markers through `pytest -p scripts.marker_dump --collect-only` — under the
same ini and confcutdir the lanes collect with — and maps the id to every lane whose
`-m` expression selects it, applying each lane's OS constraints (Windows-unsupported
modules and nodes, desktop-app modules). Anything that maps to no lane fails the run
loudly (unrouted_count drives the workflow's flaky-unrouted job): a stale or invisible
row must never quietly count as a passing recovery run.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_integration import (  # noqa: E402
    DESKTOP_APP_MODULES,
    HEADLESS_TEST_NODES,
    WINDOWS_UNSUPPORTED_MODULES,
    WINDOWS_UNSUPPORTED_NODES,
    select_marker,
)

from ucode.os_compatibility import subprocess_cross_os as process  # noqa: E402

# e2e-shards in .github/workflows/ci.yml routes tests/test_e2e.py by class; gateway is the
# residue that needs no agent CLI.
E2E_CLASSES: dict[str, tuple[str, str]] = {
    "TestClaudeLaunch": ("claude", "@anthropic-ai/claude-code"),
    "TestConfigureSubset": ("claude", "@anthropic-ai/claude-code"),
    "TestCodexLaunch": ("codex", "@openai/codex"),
    "TestGeminiLaunch": ("gemini", "@google/gemini-cli"),
    "TestGeminiFreshInstall": ("gemini", "@google/gemini-cli"),
    "TestGeminiAuthRecovery": ("gemini", "@google/gemini-cli"),
    "TestOpencodeLaunch": ("opencode", "opencode-ai@1"),
    "TestCopilotLaunch": ("copilot", "@github/copilot@1.0.106"),
    "TestPiLaunch": ("pi", "@earendil-works/pi-coding-agent"),
}
E2E_OS = ["ubuntu-latest", "windows-latest"]
UNIT_OS = ["ubuntu-latest", "windows-latest"]
# claude-mod runs the native suite on two legs; test_cowork_display.py only runs managed.
COWORK_DISPLAY_TEST = "tests/native_claude/test_cowork_display.py"

# The Cowork matrices of .github/workflows/cowork.yml, mirrored here so the planner can
# emit only the legs that have a quarantined check.
COWORK_WINDOWS_SOURCES = [
    {
        "id": "databricks",
        "name": "Databricks Hosted",
        "provider": "",
        "model": "system.ai.claude-haiku-4-5",
        "relay": False,
    },
    {
        "id": "anthropic-relay",
        "name": "Anthropic relay MPS",
        "provider": "main.ucode.ci_e2e_anthropic_relay_mps",
        "model": "claude-haiku-4-5-20251001",
        "relay": True,
    },
]
COWORK_MACOS_SOURCES = [
    {
        "id": "databricks",
        "name": "Databricks Hosted",
        "provider": "",
        "model": "system.ai.claude-haiku-4-5",
        "relay": False,
        "checks": ["file", "skill", "mcp", "routing-on", "routing-off"],
        "timeout": 353,
    },
    {
        "id": "anthropic-relay",
        "name": "Anthropic relay MPS",
        "provider": "main.ucode.ci_e2e_anthropic_relay_mps",
        "model": "claude-haiku-4-5-20251001",
        "relay": True,
        "checks": ["file", "skill", "mcp"],
        "timeout": 243,
    },
    {
        "id": "databricks-gpt",
        "name": "Databricks Hosted GPT",
        "provider": "",
        "model": "system.ai.gpt-6-luna",
        "relay": False,
        "checks": ["file"],
        "timeout": 143,
    },
    {
        "id": "databricks-oss",
        "name": "Databricks Hosted OSS",
        "provider": "",
        "model": "system.ai.glm-5-3-flash",
        "relay": False,
        "checks": ["file"],
        "timeout": 143,
    },
]
COWORK_STAGING_CHECKS = [
    {
        "id": "inference-skill",
        "name": "Inference and skill",
        "task": "skill",
        "task_name": "skill execution",
    },
    {"id": "file", "name": "File read", "task": "file", "task_name": "file read"},
    {"id": "mcp", "name": "MCP web search", "task": "mcp", "task_name": "MCP web search"},
]

UBUNTU = "ubuntu-22.04"
WINDOWS = "windows-latest"
PROTECTED_LINUX = {"group": "databricks-protected-runner-group", "labels": "linux-ubuntu-latest"}
PROTECTED_WINDOWS = {
    "group": "databricks-protected-runner-group",
    "labels": "windows-server-latest",
}

# The live lanes of .github/workflows/integration.yml that run through the shared
# live-steps action, markers exactly as each lane passes them to pytest.
LIVE_LANES = [
    {
        "id": "smoke-claude",
        "agent": "claude",
        "os": [UBUNTU, WINDOWS],
        "marker": "live and smoke and claude",
    },
    {
        "id": "smoke-codex",
        "agent": "codex",
        "os": [UBUNTU, WINDOWS],
        "marker": "live and smoke and codex",
    },
    {
        "id": "full-claude",
        "agent": "claude",
        "os": [UBUNTU, WINDOWS],
        "oauth": True,
        "marker": "live and claude and not smoke and not anthropic_mps and not codex_relay "
        "and not codex_smart_routing",
    },
    {
        "id": "full-codex",
        "agent": "codex",
        "os": [UBUNTU, WINDOWS],
        "oauth": True,
        "marker": "live and codex and not smoke and not anthropic_mps and not codex_relay "
        "and not codex_smart_routing",
    },
    {
        "id": "full-codex-smart",
        "agent": "codex",
        "os": [UBUNTU, WINDOWS],
        "oauth": True,
        "codex_version": "0.171.0",
        "marker": "live and codex and not smoke and not anthropic_mps and not codex_relay "
        "and codex_smart_routing",
    },
    {
        "id": "codex-relay",
        "agent": "codex",
        "os": [UBUNTU],
        "protected": True,
        "marker": "live and codex and codex_relay",
    },
    {
        "id": "anthropic-mps-claude",
        "agent": "claude",
        "os": [UBUNTU, WINDOWS],
        "protected": True,
        "workspace": "staging",
        "model_ledger": "staging",
        "proxy": True,
        "marker": "anthropic_mps and claude",
    },
    {
        "id": "anthropic-mps-copilot",
        "agent": "copilot",
        "os": [UBUNTU, WINDOWS],
        "protected": True,
        "workspace": "staging",
        "model_ledger": "staging",
        "proxy": True,
        "marker": "anthropic_mps and copilot",
    },
    {"id": "antigravity", "agent": "antigravity", "os": [UBUNTU], "marker": "live and antigravity"},
    {"id": "opencode", "agent": "opencode", "os": [UBUNTU, WINDOWS], "marker": "live and opencode"},
    {
        "id": "copilot",
        "agent": "copilot",
        "os": [UBUNTU, WINDOWS],
        "marker": "live and copilot and not anthropic_mps",
    },
    {"id": "vscode", "agent": "vscode", "os": [UBUNTU], "marker": "live and vscode"},
    {
        "id": "copilot-app",
        "agent": "copilot",
        "os": ["macos-latest", WINDOWS],
        "marker": "live and copilot_app",
        "module": "test_ug_copilot_app.py",
        "desktop_app": True,
        "app_asset": {
            "macos-latest": "GitHub-Copilot-darwin-arm64.zip",
            WINDOWS: "GitHub-Copilot-windows-x64-setup.exe",
        },
    },
]
# The managed lanes install both agent CLIs against the managed e2e workspace, so they
# share their own step list instead of the live-steps action.
MANAGED_LANES = [
    {
        "id": "managed-claude",
        "agent": "claude",
        "os": [UBUNTU],
        "marker": "(managed_fixture or workspace_switch) and claude and not anthropic_mps "
        "and not codex_smart_routing and not claude_relay",
    },
    {
        "id": "managed-codex",
        "agent": "codex",
        "os": [UBUNTU],
        "marker": "(managed_fixture or workspace_switch) and codex and not anthropic_mps "
        "and not codex_smart_routing and not claude_relay",
    },
    {
        "id": "managed-smart",
        "agent": "codex",
        "os": [UBUNTU],
        "codex_version": "0.171.0",
        "marker": "(managed_fixture or workspace_switch) and codex and not anthropic_mps "
        "and codex_smart_routing",
    },
]
# Lanes with bespoke step lists in integration.yml; the markers mirror their TEST_MARKER.
MANAGED_OPENCODE_LANE = {
    "id": "managed-opencode",
    "os": [UBUNTU],
    "marker": "managed_fixture and opencode",
}
DESKTOP_LANES = [
    {
        "id": "codex-desktop-macos",
        "os": ["macos-latest"],
        "marker": "managed_fixture and macos_desktop and codex",
    },
    {
        "id": "codex-desktop-windows",
        "os": [WINDOWS],
        "marker": "managed_fixture and windows_desktop and codex",
    },
]
# The headless lane completes one real noninteractive prompt journey for Claude.
HEADLESS_LANE = {
    "id": "headless-windows",
    "os": [WINDOWS],
    "marker": "live and smoke and claude",
    "node": f"tests/integration/{HEADLESS_TEST_NODES['claude']}",
}
INSTALLATION_LANES = [
    {"id": "installation", "os": [UBUNTU], "marker": "installation"},
    # On Windows the installation lane runs only test_installation.py.
    {
        "id": "installation-windows",
        "os": [WINDOWS],
        "marker": "installation",
        "module": "test_installation.py",
    },
]
ALL_INTEGRATION_LANES = [
    *LIVE_LANES,
    *MANAGED_LANES,
    MANAGED_OPENCODE_LANE,
    *DESKTOP_LANES,
    *INSTALLATION_LANES,
    HEADLESS_LANE,
]

# dedicated-cuj pins a newer Codex for the smart-routing and model-discovery CUJ files.
CUJ_CODEX_0171 = {
    "test_cuj4_smart_routing.py",
    "test_cuj7_model_discovery.py",
    "test_cuj9_model_sources.py",
}

# Every agent the integration conftest knows: collection keeps all of them, so an agent
# a lane opts into via UG_INTEGRATION_AGENTS is still visible to the planner.
INTEGRATION_AGENTS = "claude,codex,opencode,copilot,antigravity,vscode"


def load_tests(path: Path) -> list[dict[str, object]]:
    """The quarantine.json artifact the fetch job wrote; absent or corrupt is fatal here —
    the workflow already failed closed on a bad fetch, so a missing file at plan time
    means the artifact flow broke and must not look like an empty list."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return list(data["tests"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit(
            f"flaky-plan: cannot read the quarantine list at {path}: "
            f"{type(error).__name__}: {error}"
        ) from None


def e2e_group(test_id: str) -> tuple[str, str, str] | None:
    """(group, agent binary, npm package) for one tests/test_e2e.py id, else None."""
    if not test_id.startswith("tests/test_e2e.py"):
        return None
    tail = test_id.split("::", 1)[1] if "::" in test_id else ""
    test_class = tail.split("::", 1)[0] if "::" in tail else ""
    group, package = E2E_CLASSES.get(test_class, ("gateway", ""))
    return group, group, package


def collect_markers(root: Path, dump: Path, suite_args: list[str]) -> dict[str, set[str]]:
    """node id -> its markers, collected the way the lanes collect: same ini and
    confcutdir, with scripts/marker_dump.py writing the dump during collection.

    A module that fails to collect is missing from the dump, so its ids route nowhere and
    fail the run through flaky-unrouted; the rest of the suite still gets its lanes. If
    nothing was dumped, every id of the suite is unrouted the same way."""
    # A dump left by an earlier run must never stand in for this collection.
    dump.unlink(missing_ok=True)
    result = process.run(
        [sys.executable, "-m", "pytest", *suite_args, "--collect-only", "-q",
         "--continue-on-collection-errors", "-p", "scripts.marker_dump"],
        cwd=root,
        env={**os.environ, "MARKER_DUMP_FILE": str(dump),
             "UG_INTEGRATION_AGENTS": INTEGRATION_AGENTS},
        capture_output=True, text=True, timeout=600, check=False,
    )  # fmt: skip
    if result.returncode != 0 or not dump.is_file():
        print(
            f"::error::flaky-plan: marker collection failed ({' '.join(suite_args)}, "
            f"exit {result.returncode}); its uncollected ids are unrouted:\n"
            f"{result.stdout}\n{result.stderr}",
            file=sys.stderr,
        )
    if not dump.is_file():
        return {}
    markers: dict[str, set[str]] = {}
    for line in dump.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        markers[record["id"]] = set(record["markers"])
    return markers


_TOKEN = re.compile(r"\(|\)|\band\b|\bor\b|\bnot\b|[^\s()]+")


def evaluate_marker(expression: str, markers: set[str]) -> bool:
    """Evaluate a pytest -m expression against a node's markers (and/or/not, parens)."""
    tokens = _TOKEN.findall(expression)

    def parse_or(index: int) -> tuple[bool, int]:
        value, index = parse_and(index)
        while index < len(tokens) and tokens[index] == "or":
            rhs, index = parse_and(index + 1)
            value = value or rhs
        return value, index

    def parse_and(index: int) -> tuple[bool, int]:
        value, index = parse_not(index)
        while index < len(tokens) and tokens[index] == "and":
            rhs, index = parse_not(index + 1)
            value = value and rhs
        return value, index

    def parse_not(index: int) -> tuple[bool, int]:
        if index < len(tokens) and tokens[index] == "not":
            value, index = parse_not(index + 1)
            return not value, index
        return parse_atom(index)

    def parse_atom(index: int) -> tuple[bool, int]:
        if index < len(tokens) and tokens[index] == "(":
            value, index = parse_or(index + 1)
            if index >= len(tokens) or tokens[index] != ")":
                raise ValueError(f"unbalanced marker expression: {expression}")
            return value, index + 1
        if index >= len(tokens) or tokens[index] in {"and", "or", "not", ")"}:
            raise ValueError(f"invalid marker expression: {expression}")
        return tokens[index] in markers, index + 1

    value, index = parse_or(0)
    if index != len(tokens):
        raise ValueError(f"trailing tokens in marker expression: {expression}")
    return value


def _runner(lane: dict[str, object], os_name: str) -> str:
    """The runs-on value as JSON: a runner label, or the protected runner group spec."""
    if lane.get("protected"):
        return json.dumps(PROTECTED_WINDOWS if os_name == WINDOWS else PROTECTED_LINUX)
    return json.dumps(os_name)


def _lane_selects(lane: dict[str, object], markers: set[str]) -> bool:
    """The lane's composed marker (`select_marker` mirrors scripts/run_integration.py)."""
    return evaluate_marker(select_marker(lane["marker"]), markers)  # type: ignore[arg-type]


def route_integration(
    test_id: str, integration_markers: dict[str, set[str]]
) -> dict[str, list[str]]:
    """Every lane leg (lane id + OS list) that runs this tests/integration id today."""
    markers = integration_markers.get(test_id)
    if markers is None:
        return {}
    module = test_id.split("::", 1)[0].rsplit("/", 1)[1]
    node_tail = test_id.split("::", 1)[1] if "::" in test_id else ""
    desktop_ids = {lane["id"] for lane in DESKTOP_LANES}
    legs: dict[str, list[str]] = {}
    for lane in ALL_INTEGRATION_LANES:
        if lane is not HEADLESS_LANE:
            if not _lane_selects(lane, markers):
                continue
            if lane.get("module") and module != lane["module"]:
                continue
        elif test_id != lane["node"] or not _lane_selects(lane, markers):
            continue
        for os_name in lane["os"]:  # type: ignore[union-attr]
            if os_name == WINDOWS:
                bare = f"{module}::{node_tail}"
                deselected = (
                    module in WINDOWS_UNSUPPORTED_MODULES
                    # The deselect entries name the unparametrized node, so they also
                    # cover its parametrized children.
                    or any(
                        bare == node or bare.startswith(f"{node}[")
                        for node in WINDOWS_UNSUPPORTED_NODES
                    )
                )
                if deselected:
                    continue  # the Windows lanes deselect these modules and nodes
            if (
                module in DESKTOP_APP_MODULES
                and lane["id"] not in desktop_ids
                and not lane.get("desktop_app")
            ):
                continue  # desktop-app journeys run only in the desktop lanes
            legs.setdefault(str(lane["id"]), []).append(os_name)
    return legs


def route_cuj(test_id: str, cuj_markers: dict[str, set[str]]) -> str | None:
    """The dedicated-cuj leg (its file) that runs this tests/e2e_cuj id today."""
    if test_id not in cuj_markers:
        return None
    return test_id.split("::", 1)[0].rsplit("/", 1)[1]


def route_tests(tests: list[dict[str, object]], root: Path, collect: bool) -> dict[str, object]:
    """Split the quarantined ids into the lanes that can run them."""
    integration_ids: list[str] = []
    cuj_ids: list[str] = []
    routed: dict[str, object] = {
        "unit": [],
        "e2e": {},
        "claude_mod": [],
        "claude_mod_managed_only": [],
        "cowork": [],
        "integration_legs": {},
        "integration_ids": {},
        "integration_os_ids": {},
        "cuj_legs": {},
        "unrouted": [],
    }
    for entry in tests:
        test_id = str(entry["test_id"])
        if test_id.startswith("cowork::"):
            # A renamed source or a check its leg does not carry runs nowhere.
            routed["cowork" if test_id in cowork_check_ids() else "unrouted"].append(test_id)
            continue
        match = e2e_group(test_id)
        if match is not None:
            routed["e2e"].setdefault(match[0], []).append(test_id)  # type: ignore[union-attr]
            continue
        if test_id.startswith("tests/native_claude/"):
            (
                routed["claude_mod_managed_only"]
                if test_id.startswith(COWORK_DISPLAY_TEST)
                else routed["claude_mod"]
            ).append(test_id)
            continue
        if test_id.startswith("tests/integration/"):
            integration_ids.append(test_id)
            continue
        if test_id.startswith("tests/e2e_cuj/"):
            cuj_ids.append(test_id)
            continue
        if test_id.startswith("tests/"):
            routed["unit"].append(test_id)
            continue
        routed["unrouted"].append(test_id)

    integration_markers: dict[str, set[str]] = {}
    cuj_markers: dict[str, set[str]] = {}
    if collect and (integration_ids or cuj_ids):
        # The dumps land outside the checkout (the plan step must not dirty the tree), in a
        # per-call dir so parallel callers never share a dump.
        with tempfile.TemporaryDirectory(prefix="flaky-marker-dump-") as dump_dir:
            if integration_ids:
                integration_markers = collect_markers(
                    root, Path(dump_dir) / "integration.jsonl",
                    ["-c", "tests/integration/pytest.ini", "--confcutdir=tests/integration",
                     "tests/integration"],
                )  # fmt: skip
            if cuj_ids:
                cuj_markers = collect_markers(
                    root, Path(dump_dir) / "cuj.jsonl",
                    ["--confcutdir=tests/e2e_cuj", "tests/e2e_cuj"],
                )  # fmt: skip

    integration_legs: dict[str, list[str]] = routed["integration_legs"]  # type: ignore[assignment]
    lane_test_ids: dict[str, list[str]] = routed["integration_ids"]  # type: ignore[assignment]
    leg_test_ids: dict[str, dict[str, list[str]]] = routed["integration_os_ids"]  # type: ignore[assignment]
    cuj_legs: dict[str, list[str]] = routed["cuj_legs"]  # type: ignore[assignment]
    for test_id in integration_ids:
        legs = route_integration(test_id, integration_markers)
        if not legs:
            routed["unrouted"].append(test_id)
            continue
        for lane_id, os_names in legs.items():
            lane_test_ids.setdefault(lane_id, []).append(test_id)
            for os_name in os_names:
                leg_test_ids.setdefault(lane_id, {}).setdefault(os_name, []).append(test_id)
            integration_legs.setdefault(lane_id, [])
            integration_legs[lane_id].extend(
                os_name for os_name in os_names if os_name not in integration_legs[lane_id]
            )
    for test_id in cuj_ids:
        leg = route_cuj(test_id, cuj_markers)
        if leg is None:
            routed["unrouted"].append(test_id)
            continue
        cuj_legs.setdefault(leg, []).append(test_id)
    return routed


def cowork_check_ids() -> set[str]:
    """Every Cowork id a leg of cowork.yml reports, as its COWORK_QUARANTINE_IDS name them."""
    ids = {
        f"cowork::windows::{source['id']}::{check}"
        for source in COWORK_WINDOWS_SOURCES
        for check in ("inference", "file", "skill", "mcp")
    }
    # The Windows routing check runs only on the Databricks Hosted source.
    ids.add("cowork::windows::databricks::routing")
    ids.update(
        f"cowork::macos::{source['id']}::{check}"
        for source in COWORK_MACOS_SOURCES
        for check in source["checks"]  # type: ignore[union-attr]
    )
    ids.update(f"cowork::staging::anthropic::{check['id']}" for check in COWORK_STAGING_CHECKS)
    return ids


def cowork_legs(cowork_ids: list[str]) -> dict[str, list[dict[str, object]]]:
    """The matrix legs with at least one quarantined check, per Cowork lane.

    A leg keeps its full check set — a leg's checks share one configured Desktop
    session, and the recovery rules need every lane of a row covered, not only the
    checks that failed when it was quarantined. The shared Cowork workflow gates each
    check step in strict mode, so only the quarantined checks (plus the journeys they
    depend on) actually run."""
    quarantined = set(cowork_ids)
    legs: dict[str, list[dict[str, object]]] = {
        "windows": [],
        "macos": [],
        "staging": [],
    }
    for source in COWORK_WINDOWS_SOURCES:
        prefix = f"cowork::windows::{source['id']}::"
        if any(test_id.startswith(prefix) for test_id in quarantined):
            legs["windows"].append(source)
    for source in COWORK_MACOS_SOURCES:
        prefix = f"cowork::macos::{source['id']}::"
        if any(test_id.startswith(prefix) for test_id in quarantined):
            legs["macos"].append(source)
    for check in COWORK_STAGING_CHECKS:
        if f"cowork::staging::anthropic::{check['id']}" in quarantined:
            legs["staging"].append(check)
    return legs


def _cuj_name(root: Path, test: str) -> str:
    match = re.search(r'^CUJ_NAME = "(.*)"$', (root / "tests/e2e_cuj" / test).read_text(), re.M)
    if match is None:
        raise SystemExit(f"flaky-plan: {test} must define CUJ_NAME")
    return match.group(1)


def _os_label(os_name: str) -> str:
    return {"ubuntu-22.04": "ubuntu", "windows-latest": "windows", "macos-latest": "macos"}.get(
        os_name, os_name
    )


def _leg_ids_file(lane_id: str, os_name: str) -> str:
    return f"{lane_id}-{_os_label(os_name)}-ids.txt"


def _write_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as output:
            output.write(f"{name}<<EOF\n{value}\nEOF\n")


def _write_ids(plan_dir: Path, name: str, ids: list[str]) -> None:
    (plan_dir / name).write_text("".join(f"{test_id}\n" for test_id in ids), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("quarantine", help="quarantine.json written by the fetch job")
    parser.add_argument(
        "--plan-dir", default="flaky-plan", help="directory for the per-lane id files artifact"
    )
    parser.add_argument(
        "--no-collect",
        action="store_true",
        help="skip the pytest marker collection (tests only; the workflow always collects)",
    )
    args = parser.parse_args(argv)
    plan_dir = Path(args.plan_dir)
    plan_dir.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parents[1]

    tests = load_tests(Path(args.quarantine))
    routed = route_tests(tests, root, collect=not args.no_collect)
    legs = cowork_legs(routed["cowork"])

    e2e: dict[str, list[str]] = routed["e2e"]  # type: ignore[assignment]
    e2e_matrix = [
        {"os": os_name, "group": group, "agent": group, "package": package}
        for group in sorted(e2e)
        for package in [e2e_group(e2e[group][0])[2]]  # type: ignore[index]
        for os_name in E2E_OS
    ]
    for group, ids in sorted(e2e.items()):
        _write_ids(plan_dir, f"e2e-{group}-ids.txt", sorted(ids))
    _write_ids(plan_dir, "unit-ids.txt", sorted(routed["unit"]))
    _write_ids(plan_dir, "claude-mod-unmanaged-ids.txt", sorted(routed["claude_mod"]))
    _write_ids(
        plan_dir,
        "claude-mod-managed-ids.txt",
        sorted(routed["claude_mod"] + routed["claude_mod_managed_only"]),
    )

    # Integration and CUJ lanes: one id file per lane, plus one per (lane, OS) leg that
    # holds only the ids that leg runs (a lane's OS legs deselect different ids), and
    # matrix entries for the workflow's parameterized jobs.
    integration_legs: dict[str, list[str]] = routed["integration_legs"]  # type: ignore[assignment]
    lane_test_ids: dict[str, list[str]] = routed["integration_ids"]  # type: ignore[assignment]
    leg_test_ids: dict[str, dict[str, list[str]]] = routed["integration_os_ids"]  # type: ignore[assignment]
    cuj_legs: dict[str, list[str]] = routed["cuj_legs"]  # type: ignore[assignment]
    live_matrix = []
    managed_matrix = []
    desktop_matrix = []
    opencode_ids: list[str] = []
    headless_ids: list[str] = []
    installation_ids: list[str] = []
    installation_windows_ids: list[str] = []
    live_ids = {lane["id"] for lane in LIVE_LANES}
    managed_ids = {lane["id"] for lane in MANAGED_LANES}
    desktop_ids = {lane["id"] for lane in DESKTOP_LANES}
    for lane_id, os_names in sorted(integration_legs.items()):
        lane_ids = sorted(lane_test_ids[lane_id])
        _write_ids(plan_dir, f"{lane_id}-ids.txt", lane_ids)
        for os_name in os_names:
            _write_ids(
                plan_dir, _leg_ids_file(lane_id, os_name), sorted(leg_test_ids[lane_id][os_name])
            )
        if lane_id == MANAGED_OPENCODE_LANE["id"]:
            opencode_ids = lane_ids
        elif lane_id == HEADLESS_LANE["id"]:
            headless_ids = lane_ids
        elif lane_id == "installation":
            installation_ids = lane_ids
        elif lane_id == "installation-windows":
            installation_windows_ids = lane_ids
        elif lane_id in live_ids:
            lane = next(item for item in LIVE_LANES if item["id"] == lane_id)
            for os_name in sorted(os_names):
                live_matrix.append(
                    {
                        "lane": lane_id,
                        "os": os_name,
                        "runner": _runner(lane, os_name),
                        "agent": lane["agent"],
                        "marker": lane["marker"],
                        "artifact": f"flaky-integration-{lane_id}-{_os_label(os_name)}",
                        "ids_file": _leg_ids_file(lane_id, os_name),
                        "workspace": lane.get("workspace", "ci"),
                        "oauth": bool(lane.get("oauth")),
                        "model_ledger": lane.get("model_ledger", ""),
                        "codex_version": lane.get("codex_version", ""),
                        "proxy": bool(lane.get("proxy")),
                        "desktop_app": bool(lane.get("desktop_app")),
                        "app_asset": lane.get("app_asset", {}).get(os_name, ""),
                    }
                )
        elif lane_id in managed_ids:
            lane = next(item for item in MANAGED_LANES if item["id"] == lane_id)
            managed_matrix.append(
                {
                    "lane": lane_id,
                    "agent": lane["agent"],
                    "smart": lane_id == "managed-smart",
                    "codex_version": lane.get("codex_version", ""),
                }
            )
        elif lane_id in desktop_ids:
            for os_name in sorted(os_names):
                desktop_matrix.append(
                    {"lane": lane_id, "os": os_name, "ids_file": _leg_ids_file(lane_id, os_name)}
                )

    cuj_matrix = []
    for test in sorted(cuj_legs):
        _write_ids(plan_dir, f"cuj-{test}-ids.txt", sorted(cuj_legs[test]))
        cuj_matrix.append(
            {
                "test": test,
                "name": _cuj_name(root, test),
                "codex_version": "0.171.0" if test in CUJ_CODEX_0171 else "",
                "artifact": f"flaky-cuj-{test.removesuffix('.py')}",
            }
        )

    _write_output("unit_matrix", json.dumps(UNIT_OS if routed["unit"] else []))
    _write_output("unit_count", str(len(routed["unit"])))
    _write_output("e2e_matrix", json.dumps(e2e_matrix))
    _write_output("e2e_count", str(len(e2e_matrix)))
    _write_output(
        "claude_mod_count", str(len(routed["claude_mod"]) + len(routed["claude_mod_managed_only"]))
    )
    _write_output("cowork_windows_matrix", json.dumps(legs["windows"]))
    _write_output("cowork_windows_count", str(len(legs["windows"])))
    _write_output("cowork_macos_matrix", json.dumps(legs["macos"]))
    _write_output("cowork_macos_count", str(len(legs["macos"])))
    _write_output("cowork_staging_matrix", json.dumps(legs["staging"]))
    _write_output("cowork_staging_count", str(len(legs["staging"])))
    _write_output("integration_matrix", json.dumps(live_matrix))
    _write_output("integration_count", str(len(live_matrix)))
    _write_output("managed_matrix", json.dumps(managed_matrix))
    _write_output("managed_count", str(len(managed_matrix)))
    _write_output("managed_opencode_count", str(len(opencode_ids)))
    _write_output("codex_desktop_matrix", json.dumps(desktop_matrix))
    _write_output("codex_desktop_count", str(len(desktop_matrix)))
    _write_output("headless_count", str(len(headless_ids)))
    _write_output("installation_count", str(len(installation_ids)))
    _write_output("installation_windows_count", str(len(installation_windows_ids)))
    _write_output("cuj_matrix", json.dumps(cuj_matrix))
    _write_output("cuj_count", str(len(cuj_matrix)))
    _write_output("unrouted_count", str(len(routed["unrouted"])))
    _write_output("unrouted", json.dumps(sorted(routed["unrouted"])))

    summary = {
        "unit": sorted(routed["unit"]),
        "e2e": {group: sorted(ids) for group, ids in sorted(e2e.items())},
        "claude_mod": sorted(routed["claude_mod"] + routed["claude_mod_managed_only"]),
        "cowork": sorted(routed["cowork"]),
        "integration": {
            lane_id: sorted(lane_test_ids[lane_id]) for lane_id in sorted(lane_test_ids)
        },
        "cuj": {test: sorted(ids) for test, ids in sorted(cuj_legs.items())},
        "unrouted": sorted(routed["unrouted"]),
    }
    (plan_dir / "plan.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"flaky-plan: {len(tests)} quarantined test(s)")
    print(
        f"flaky-plan: unit={len(routed['unit'])} e2e-legs={len(e2e_matrix)} "
        f"claude-mod={len(summary['claude_mod'])} cowork={len(routed['cowork'])} "
        f"live-legs={len(live_matrix)} managed={len(managed_matrix)} "
        f"desktop={len(desktop_matrix)} opencode={len(opencode_ids)} "
        f"headless={len(headless_ids)} install={len(installation_ids)}/"
        f"{len(installation_windows_ids)} cuj={len(cuj_matrix)} "
        f"unrouted={len(routed['unrouted'])}"
    )
    # The workflow's flaky-unrouted job fails the run on unrouted_count; exiting nonzero
    # here would skip every lane, so the other quarantined tests would get no evidence.
    for test_id in summary["unrouted"]:
        print(f"::error::No lane runs quarantined test {test_id}; fix or un-quarantine the row")
    return 0


if __name__ == "__main__":
    sys.exit(main())
