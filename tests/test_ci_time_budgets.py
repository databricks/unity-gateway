"""Contracts for CI job time budgets."""

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from scripts.ci_time_budget import junit_has_retries

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPT = ROOT / "scripts" / "ci_time_budget.py"
BUDGETS = ROOT / ".github" / "ci-time-budgets.json"


def _workflow_jobs(name):
    source = (WORKFLOWS / name).read_text(encoding="utf-8")
    return dict(re.findall(r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)", source))


def test_every_ci_job_checks_a_budget():
    assert BUDGETS.is_file(), "CI jobs have no shared budgets yet"
    budgets = json.loads(BUDGETS.read_text(encoding="utf-8"))
    live_steps_use = "- uses: ./.ug-ci-trusted/.github/actions/live-steps"
    live_steps = (ROOT / ".github/actions/live-steps/action.yml").read_text(encoding="utf-8")
    assert "- name: Mark setup done" in live_steps
    for workflow, budget_key in (
        ("ci", "ci"),
        ("integration", "integration"),
        ("publish-skills-test", "publish-skills-test"),
        ("user-journey-test-required", "user-journey-test-required"),
        ("zizmor", "zizmor"),
    ):
        source = (WORKFLOWS / f"{workflow}.yml").read_text().split("\njobs:\n", 1)[1]
        jobs = dict(re.findall(r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)", source))
        for job_id, job in jobs.items():
            if re.search(r"(?m)^    uses: ", job):
                continue
            assert job_id in budgets[budget_key], (workflow, job_id)
            variants = budgets[budget_key][job_id]
            assert variants and all(
                set(budget) == {"setup", "run", "total"} for budget in variants.values()
            )
            name = re.search(r"(?m)^    name: (.+)$", job).group(1)
            if "${{" not in name:
                assert name in variants, (workflow, job_id, name)
            if shared_steps := re.search(r"(?m)^    steps: \*([a-z-]+)-steps$", job):
                job = jobs[shared_steps.group(1)]
            assert "budget-start" in job or "Start the budget clock" in job, (workflow, job_id)
            # Live lanes mark setup done inside the shared action.
            assert (
                "budget-setup-done" in job
                or "Mark setup done" in job
                or live_steps_use in job
                or ("BUDGET_RUN_STARTED=" in job and "BUDGET_RUN_ENDED=" in job)
            ), (workflow, job_id)
            assert "budget-check" in job or "Check this job's time budget" in job, (
                workflow,
                job_id,
            )

    gate = (WORKFLOWS / "security-gate.yml").read_text()
    assert "Check the gate time budget" in gate
    assert "actions/checkout" not in gate


def test_job_over_budget_fails(tmp_path):
    budgets = tmp_path / "budgets.json"
    budgets.write_text(
        json.dumps({"ci": {"sample": {"sample": {"setup": 10, "run": 20, "total": 30}}}})
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(budgets),
            "--workflow",
            "ci",
            "--job",
            "sample",
            "--name",
            "sample",
            "--started",
            "100",
            "--run-started",
            "110",
            "--ended",
            "131",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "over budget" in result.stdout.lower()


@pytest.mark.parametrize(
    ("workflow", "job", "name", "seconds", "exit_code"),
    [
        ("integration", "managed-opencode", "Managed OpenCode self-managed", 215.952, 0),
        (
            "integration",
            "dedicated-cuj",
            "E2E CUJs · CUJ 8 · Second managed-settings writer",
            305.115,
            0,
        ),
        ("integration", "antigravity", "Full journeys · Antigravity · Linux", 630.908, 0),
        ("ci", "unit-windows", "Unit tests · Windows · 6/64", 92.774, 0),
        ("ci", "e2e-shards", "Agent launch tests · OpenCode · Linux", 364.069, 0),
        ("ci", "e2e-shards", "Agent launch tests · OpenCode · Linux", 356.023, 0),
        ("integration", "managed-opencode", "Managed OpenCode self-managed", 240, 0),
        ("integration", "managed-opencode", "Managed OpenCode self-managed", 240.001, 1),
    ],
)
@pytest.mark.parametrize("retried", [False, True])
@pytest.mark.parametrize("report_count", [1, 2])
def test_retry_budget_covers_recovered_runs_and_rejects_overruns(
    tmp_path, workflow, job, name, seconds, exit_code, retried, report_count
):
    # JUnit suite time includes failed attempts and retry delays, even after recovery.
    marker = '<property name="ug_retried" value="true"/>' if retried else ""
    reports = []
    for index in range(report_count):
        report = tmp_path / f"junit-{index}.xml"
        report.write_text(
            f'<testsuites><testsuite time="{seconds / report_count}"><testcase>'
            f"<properties>{marker}</properties></testcase></testsuite></testsuites>"
        )
        reports.extend(["--junit", str(report)])
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(BUDGETS),
            "--workflow",
            workflow,
            "--job",
            job,
            "--name",
            name,
            "--started",
            "100",
            "--run-started",
            "110",
            "--ended",
            "1000",
            "--run-seconds",
            "0",
            *reports,
        ],
        text=True,
        capture_output=True,
    )
    expected = exit_code if retried else 1
    assert result.returncode == expected, result.stdout + result.stderr
    assert f"run: {seconds:g}s /" in result.stdout
    if expected:
        assert "::error::Over budget" in result.stdout


@pytest.mark.parametrize("workers", [0, 2])
@pytest.mark.parametrize("scenario", ["clean", "call", "setup", "teardown", "failed", "no_retry"])
def test_real_pytest_retry_evidence_survives_junit_and_xdist(tmp_path, workers, scenario):
    case = tmp_path / "test_attempt.py"
    case.write_text(
        textwrap.dedent(f"""\
        import pytest
        attempts = 0

        @pytest.fixture
        def attempt():
            global attempts
            attempts += 1
            if {scenario!r} == 'setup':
                assert attempts > 1
            yield
            if {scenario!r} == 'teardown':
                assert attempts > 1

        def test_attempt(attempt):
            if {scenario!r} == 'call':
                assert attempts > 1
            assert {scenario!r} not in ('failed', 'no_retry')
        """)
    )
    report = tmp_path / "junit.xml"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "tests.retry_budget",
            "-o",
            "addopts=",
            "-n",
            str(workers),
            "--reruns",
            "0" if scenario == "no_retry" else "1",
            f"--confcutdir={tmp_path}",
            f"--junitxml={report}",
            str(case),
        ],
        cwd=ROOT,
        env={**os.environ, "PYTEST_ADDOPTS": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == (1 if scenario in ("failed", "no_retry") else 0), (
        result.stdout + result.stderr
    )
    root = ET.parse(report).getroot()
    assert junit_has_retries(root) == (scenario not in ("clean", "no_retry"))


def test_duplicate_junit_cases_without_retry_marker_do_not_get_extra_time():
    root = ET.fromstring(
        '<testsuites><testsuite><testcase classname="a" name="b"><failure/></testcase>'
        '<testcase classname="a" name="b"><error/></testcase></testsuite></testsuites>'
    )
    assert not junit_has_retries(root)


def test_live_shard_setup_summary_shows_download_stalls_outside_test_budget(tmp_path):
    source = (WORKFLOWS / "integration.yml").read_text(encoding="utf-8")
    job = source.split("\n  live-shard-times:\n", 1)[1].split("\n  cujs:\n", 1)[0]
    steps = (
        "*budget-start",
        "actions/checkout@",
        "Mark live-shard checkout complete",
        "pattern: integration-full-*-windows-latest-shard*",
        "Mark full-shard download complete",
        "pattern: integration-full-*-ubuntu-22.04*shard*",
        "Mark Linux-full-shard download complete",
        "pattern: integration-anthropic-mps-claude-windows-latest-shard*",
        "Mark MPS-shard download complete",
        "pattern: e2e-cujs-*shard*",
        "Mark CUJ-shard download complete",
        "pattern: integration-managed-codex-smart-routing-shard*",
        "Mark managed-smart-shard download complete",
        "*budget-setup-done",
        "Summarize live-shard setup",
        "*budget-check",
    )
    positions = [job.index(step) for step in steps]
    assert positions == sorted(positions)
    block = job.split("      - name: Summarize live-shard setup\n", 1)[1].split("\n      - ", 1)[0]
    script = textwrap.dedent(block.split("        run: |\n", 1)[1])
    summary = tmp_path / "summary.md"
    env = {
        **os.environ,
        "GITHUB_STEP_SUMMARY": str(summary),
        "BUDGET_JOB_STARTED": "100",
        "BUDGET_COVERAGE_CHECKOUT_DONE": "104",
        "BUDGET_COVERAGE_FULL_DONE": "234",
        "BUDGET_COVERAGE_LINUX_FULL_DONE": "235",
        "BUDGET_COVERAGE_MPS_DONE": "236",
        "BUDGET_COVERAGE_CUJ_DONE": "237",
        "BUDGET_COVERAGE_MANAGED_SMART_DONE": "238",
        "BUDGET_RUN_STARTED": "239",
    }
    bash = shutil.which("bash")
    assert bash is not None
    subprocess.run([bash, "-eu", "-c", script], env=env, check=True)
    text = summary.read_text()
    for row in (
        "| Checkout and clock start | 4 |",
        "| Full-shard artifacts | 130 |",
        "| Linux-full-shard artifacts | 1 |",
        "| MPS-shard artifacts | 1 |",
        "| CUJ-shard artifacts | 1 |",
        "| Managed-smart-shard artifacts | 1 |",
        "| Other setup | 1 |",
    ):
        assert row in text
    budgets = json.loads(BUDGETS.read_text(encoding="utf-8"))
    assert budgets["integration"]["live-shard-times"]["Live shard coverage"] == {
        "setup": 20,
        "run": 40,
        "total": 45,
    }
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(BUDGETS),
            "--workflow",
            "integration",
            "--job",
            "live-shard-times",
            "--name",
            "Live shard coverage",
            "--started",
            "100",
            "--run-started",
            "239",
            "--ended",
            "240",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "::notice::Setup over budget: 139s > 20s" in result.stdout


def test_job_within_budget_passes(tmp_path):
    budgets = tmp_path / "budgets.json"
    budgets.write_text(
        json.dumps({"ci": {"sample": {"sample": {"setup": 10, "run": 20, "total": 30}}}})
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(budgets),
            "--workflow",
            "ci",
            "--job",
            "sample",
            "--name",
            "sample",
            "--started",
            "100",
            "--run-started",
            "110",
            "--ended",
            "130",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_dependency_changes_make_overruns_a_notice(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for key, value in (("user.name", "CI Test"), ("user.email", "ci-test@example.invalid")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    (repo / "pyproject.toml").write_text("version = '1'\n")
    subprocess.run(["git", "-C", str(repo), "add", "pyproject.toml"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    (repo / "pyproject.toml").write_text("version = '2'\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "change dependencies"], check=True)
    changed = subprocess.check_output(
        [
            "git",
            "-C",
            str(repo),
            "diff",
            "--name-only",
            "HEAD^1",
            "HEAD",
            "--",
            "uv.lock",
            "pyproject.toml",
        ],
        text=True,
    )
    budgets = tmp_path / "budgets.json"
    budgets.write_text(
        json.dumps({"ci": {"sample": {"sample": {"setup": 10, "run": 20, "total": 30}}}})
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(budgets),
            "--workflow",
            "ci",
            "--job",
            "sample",
            "--name",
            "sample",
            "--started",
            "100",
            "--run-started",
            "110",
            "--ended",
            "131",
            "--changed-files",
            changed,
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "::notice::" in result.stdout


def test_blocking_jobs_do_not_suppress_budget_failures():
    for workflow in (
        "ci",
        "integration",
        "publish-skills-test",
        "user-journey-test-required",
        "zizmor",
    ):
        source = (WORKFLOWS / f"{workflow}.yml").read_text()
        check = re.split(
            r"(?m)^(?:      - |  [a-z0-9-]+:)",
            source.split("name: Check this job's time budget\n", 1)[1],
            maxsplit=1,
        )[0]
        assert "if: ${{ github.event_name == 'pull_request' && !cancelled() }}" in check
        assert "continue-on-error:" not in check
        if workflow != "user-journey-test-required":
            assert "git diff --name-only HEAD^1 HEAD -- uv.lock pyproject.toml" in check
            assert '--changed-files "$changed"' in check
        jobs = dict(
            re.findall(
                r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)",
                source.split("\njobs:\n", 1)[1],
            )
        )
        for job_id, job in jobs.items():
            if re.search(r"(?m)^    (?:uses: |continue-on-error: true$)", job):
                continue
            if shared_steps := re.search(r"(?m)^    steps: \*([a-z-]+)-steps$", job):
                job = jobs[shared_steps.group(1)]
            check = re.search(
                r"(?m)^      - (?:[&*]budget-check\b|name: Check this job's time budget$)", job
            )
            assert check, (workflow, job_id)
            assert not re.search(r"(?m)^      - ", job[check.end() :]), (workflow, job_id)

    gate = (WORKFLOWS / "security-gate.yml").read_text()
    check = gate.split("      - name: Check the gate time budget\n", 1)[1]
    assert "continue-on-error:" not in check
    assert "exit 1" in check


@pytest.mark.parametrize(
    ("budget", "phase"),
    [
        ({"setup": 10, "run": 19, "total": 100}, "run"),
        ({"setup": 10, "run": 20, "total": 19}, "total"),
    ],
)
@pytest.mark.parametrize("retried", [False, True])
def test_each_work_phase_independently_fails_when_over_budget(tmp_path, budget, phase, retried):
    budgets = tmp_path / "budgets.json"
    budgets.write_text(json.dumps({"ci": {"sample": {"sample": budget}}}))
    report = tmp_path / "junit.xml"
    marker = '<property name="ug_retried" value="true"/>' if retried else ""
    report.write_text(
        f'<testsuites><testsuite time="999"><testcase><properties>{marker}'
        "</properties></testcase></testsuite></testsuites>"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(budgets),
            "--workflow",
            "ci",
            "--job",
            "sample",
            "--name",
            "sample",
            "--started",
            "100",
            "--run-started",
            "110",
            "--ended",
            "150" if retried else "130",
            "--retry-junit",
            str(report),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert f"{phase} " in result.stdout.split("::error::", 1)[1]
    assert f"run: {40 if retried else 20}s /" in result.stdout
    assert "setup: 10s / 10s" in result.stdout


def test_every_dynamic_ci_shard_has_a_budget():
    budgets = json.loads(BUDGETS.read_text(encoding="utf-8"))
    source = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    jobs = dict(re.findall(r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)", source))
    for os_name, job_id in (("Linux", "unit-linux"), ("Windows", "unit-windows")):
        shard_list = re.search(r"shard: \[([^\]]+)\]", jobs[job_id], re.DOTALL).group(1)
        shards = [int(value.strip()) for value in shard_list.split(",")]
        expected = {f"Unit tests · {os_name} · {shard}/{len(shards)}" for shard in shards}
        assert set(budgets["ci"][job_id]) == expected

    shard_job = jobs["e2e-shards"]
    groups = re.search(r"group: \[([^\]]+)\]", shard_job).group(1).split(", ")
    names = re.findall(r"(?m)^            name: (.+)$", shard_job)
    # The Windows OpenCode leg runs as four shards of the same name, so only that name
    # repeats; all shard legs report the one shared budget entry.
    assert len(set(names)) == len(groups)
    repeated = {name for name in names if names.count(name) > 1}
    assert repeated == {"Agent launch tests · OpenCode"}
    expected = {f"{name} · {os_name}" for name in names for os_name in ("Linux", "Windows")}
    assert set(budgets["ci"]["e2e-shards"]) == expected

    expected = set()
    for path in (ROOT / "tests/e2e_cuj").glob("test_*.py"):
        name = re.search(r'^CUJ_NAME = "(.+)"$', path.read_text(encoding="utf-8"), re.MULTILINE)
        assert name, path
        expected.add(f"E2E CUJs · {name.group(1)}")
    assert set(budgets["integration"]["dedicated-cuj"]) == expected


def test_budget_steps_do_not_run_in_merge_queue():
    for workflow in ("ci", "security-gate", "publish-skills-test", "zizmor"):
        current = (WORKFLOWS / f"{workflow}.yml").read_text(encoding="utf-8")
        assert _merge_queue_shape(current), workflow


def _merge_queue_shape(source):
    jobs = dict(
        re.findall(
            r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)",
            source.split("\njobs:\n", 1)[1],
        )
    )
    result = {}
    for job_id, job in jobs.items():
        header, _, steps = job.partition("\n    steps:")
        condition = re.search(r"(?m)^    if: (.*)$", header)
        if condition and "github.event_name != 'merge_group'" in condition.group(1):
            if "||" not in condition.group(1):
                continue
        metadata = tuple(re.findall(r"(?m)^    (name|needs|if|uses): (.*)$", header))
        selected = []
        for block in re.split(r"(?m)^      - ", steps)[1:]:
            first = block.split("\n", 1)[0]
            budget_alias = re.match(r"\*budget-(?:start|setup-done|check)$", first)
            budget_step = re.match(r"&budget-(?:start|setup-done|check)$", first) or first in {
                "name: Start the budget clock",
                "name: Mark setup done",
                "name: Check this job's time budget",
                "name: Start the gate budget clock",
                "name: Check the gate time budget",
            }
            if budget_alias:
                continue
            if budget_step:
                assert "github.event_name == 'pull_request'" in block, first
                continue
            if first.startswith("uses: actions/checkout@") and (
                "if: ${{ github.event_name == 'pull_request' }}" in block
            ):
                continue
            if (
                "github.event_name == 'pull_request' || github.event_name == 'issue_comment'"
                in block
            ):
                continue
            lines = [
                line
                for line in block.splitlines()
                if not line.lstrip().startswith("#")
                and line.strip()
                != "fetch-depth: ${{ github.event_name == 'pull_request' && 2 || 1 }}"
            ]
            selected.append("\n".join(lines).strip())
        result[job_id] = (metadata, selected)
    return result


def test_every_integration_matrix_variant_has_a_budget():
    budgets = json.loads(BUDGETS.read_text(encoding="utf-8"))
    jobs = _workflow_jobs("integration.yml")

    def values(suite, job, field):
        match = re.search(rf"(?m)^        {field}: (.+)$", suite[job])
        assert match, (job, field)
        expression = match.group(1)
        if expression.startswith("["):
            return [value.strip().strip("'\"") for value in expression[1:-1].split(",")]
        assert "fromJSON(" in expression, (job, field, expression)
        choices = re.findall(r"'(\[[^']+\])'", expression)
        assert choices, (job, field, expression)
        return sorted({value for choice in choices for value in json.loads(choice)})

    def os_name(value):
        return "Windows" if value == "windows-latest" else "Linux"

    expected = {
        "smoke": {
            f"Smoke journeys · {agent.capitalize()} · {os_name(os)}"
            for agent in values(jobs, "smoke", "agent")
            for os in values(jobs, "smoke", "os")
        }
    }
    for job_id in ("full", "full-codex-windows"):
        full_matrix = jobs[job_id].split("      matrix:\n", 1)[1].split("\n    env:", 1)[0]
        full_entries = []
        for block in re.split(r"(?m)^          - ", full_matrix)[1:]:
            fields = dict(line.strip().split(":", 1) for line in block.splitlines() if ":" in line)
            full_entries.append({key: value.strip().strip('"') for key, value in fields.items()})
        expected[job_id] = {
            f"Full journeys · {entry['agent'].capitalize()} · {os_name(entry['os'])}"
            + (" · Smart routing" if entry.get("smart_routing") == "true" else "")
            for entry in full_entries
        }
    # The Claude legs (anthropic-mps) and Copilot legs (anthropic-mps-copilot)
    # of the staging lane each keep their own budget variants.
    mps_matrix = jobs["anthropic-mps"].split("      matrix:\n", 1)[1].split("\n    env:", 1)[0]
    anthropic = set()
    for block in re.split(r"(?m)^          - ", mps_matrix)[1:]:
        fields = dict(line.strip().split(":", 1) for line in block.splitlines() if ":" in line)
        entry = {key: value.strip().strip('"') for key, value in fields.items()}
        anthropic.add(f"Anthropic MPS - Staging workspace · Claude · {os_name(entry['os'])}")
    expected["anthropic-mps"] = anthropic
    expected["anthropic-mps-copilot"] = {
        f"Anthropic MPS - Staging workspace · Copilot · {os_name(os)}"
        for os in values(jobs, "anthropic-mps-copilot", "os")
    }
    for job, label in (
        ("opencode", "OpenCode"),
        ("copilot", "Copilot"),
    ):
        expected[job] = {
            f"Full journeys · {label} · {os_name(os)}" for os in values(jobs, job, "os")
        }
    expected["managed"] = {
        f"Managed config · {agent.capitalize()}" for agent in values(jobs, "managed", "agent")
    }
    expected["managed-smart"] = {"Managed config · Codex · Smart routing"}
    assert "BUDGET_WORKFLOW: integration" in jobs["managed-smart"]
    assert "BUDGET_JOB_NAME: Managed config · Codex · Smart routing" in jobs["managed-smart"]
    assert "steps: *managed-steps" in jobs["managed-smart"]
    # integration.yml calls the shared cowork.yml, whose leg tables are its input defaults.
    cowork = (WORKFLOWS / "cowork.yml").read_text(encoding="utf-8")
    for job, platform, sources_input in (
        ("cowork-inference-windows", "Windows", "windows_sources"),
        ("cowork-inference-macos", "macOS", "macos_sources"),
    ):
        default = re.search(
            rf"(?m)^      {sources_input}:\n(?:        .+\n)*?        default: '(.+)'$", cowork
        )
        assert default, sources_input
        expected[job] = {
            f"Cowork desktop tasks · {platform} · {source['name']}"
            for source in json.loads(default.group(1))
        }
    for job, names in expected.items():
        assert names, job
        assert set(budgets["integration"][job]) == names

    publisher = (WORKFLOWS / "publish-skills-test.yml").read_text(encoding="utf-8")
    versions = re.search(r"(?m)^        python: \[([^\]]+)\]", publisher).group(1)
    expected_publishers = {
        f"Publisher tests (Python {version.strip().strip(chr(39))})"
        for version in versions.split(",")
    }
    assert set(budgets["publish-skills-test"]["tests"]) == expected_publishers


def test_budget_steps_do_not_inherit_job_level_secrets():
    # The shared live-steps action runs the budget steps for every live lane.
    for workflow in ("ci", "integration", "publish-skills-test", "zizmor"):
        source = (WORKFLOWS / f"{workflow}.yml").read_text(encoding="utf-8")
        secret_free = source.split("env: &budget-secret-free\n", 1)[1].split("        run:", 1)[0]
        check = re.split(
            r"(?m)^(?:      - |  [a-z0-9-]+:)",
            source.split("name: Check this job's time budget\n", 1)[1],
            maxsplit=1,
        )[0]
        cleared_at_start = set(re.findall(r"(?m)^          ([A-Z_]+): ''$", secret_free))
        cleared_at_check = set(re.findall(r"(?m)^          ([A-Z_]+): ''$", check))
        if workflow == "integration":
            configure = (ROOT / "scripts/cowork-inference/configure.ps1").read_text()
            exported = set(re.findall(r'"([A-Z_]*PAT)=\$pat"', configure))
            assert exported == {"UG_COWORK_PAT"}
            assert exported <= cleared_at_check
        jobs = dict(
            re.findall(
                r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)",
                source.split("\njobs:\n", 1)[1],
            )
        )
        for job_id, job in jobs.items():
            if re.search(r"(?m)^    uses: ", job):
                continue
            header = job.split("\n    steps:", 1)[0]
            names = set(re.findall(r"(?m)^      ([A-Z_]+): .*secrets\.", header))
            assert names <= cleared_at_start, (workflow, job_id, names - cleared_at_start)
            assert names <= cleared_at_check, (workflow, job_id, names - cleared_at_check)

    # The shared live-steps action marks setup done inside every live lane;
    # its cleared list must cover every secret the calling jobs set.
    action = (ROOT / ".github/actions/live-steps/action.yml").read_text(encoding="utf-8")
    action_cleared = set(re.findall(r"(?m)^        ([A-Z_]+): ''$", action))
    assert action_cleared
    for workflow_name in ("integration.yml", "integration-advisory.yml"):
        for job_id, job in _workflow_jobs(workflow_name).items():
            if re.search(r"(?m)^    uses: ", job):
                continue
            header = job.split("\n    steps:", 1)[0]
            names = set(re.findall(r"(?m)^      ([A-Z_]+): .*secrets\.", header))
            assert names <= action_cleared, (workflow_name, job_id, names - action_cleared)


def test_trusted_user_journey_budget_fails_on_overrun(tmp_path):
    import os
    import textwrap

    source = (WORKFLOWS / "user-journey-test-required.yml").read_text(encoding="utf-8")
    check = source.split("      - name: Check this job's time budget\n", 1)[1]
    python = check.split("          python3 - <<'PY'\n", 1)[1].split("\n          PY", 1)[0]
    budget_dir = tmp_path / "budget-source" / ".github"
    budget_dir.mkdir(parents=True)
    (budget_dir / "ci-time-budgets.json").write_text(
        json.dumps(
            {
                "user-journey-test-required": {
                    "require-user-journey-test": {
                        "User Journey Test Required": {"setup": 10, "run": 20, "total": 30}
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(python)],
        cwd=tmp_path,
        env={
            **os.environ,
            "BUDGET_JOB_STARTED": "100",
            "BUDGET_RUN_STARTED": "110",
            "BUDGET_ENDED": "131",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Over budget" in result.stderr


def test_over_budget_with_changed_dependency_files_is_a_notice(tmp_path):
    budgets = tmp_path / "budgets.json"
    budgets.write_text(
        json.dumps({"ci": {"sample": {"sample": {"setup": 10, "run": 20, "total": 30}}}})
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(budgets),
            "--workflow",
            "ci",
            "--job",
            "sample",
            "--name",
            "sample",
            "--started",
            "100",
            "--run-started",
            "110",
            "--ended",
            "131",
            "--changed-files",
            "pyproject.toml",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "::notice::" in result.stdout


def test_budget_diff_uses_merge_parent_when_recorded_base_moved(tmp_path):
    import shlex

    repo = tmp_path / "source"
    subprocess.run(["git", "init", "-q", "-b", "ci-base", str(repo)], check=True)
    for key, value in (("user.name", "CI Test"), ("user.email", "ci-test@example.invalid")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    (repo / "pyproject.toml").write_text("version = '1'\n")
    (repo / "note.txt").write_text("before\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    recorded_base = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(["git", "-C", str(repo), "checkout", "-qb", "feature"], check=True)
    (repo / "pyproject.toml").write_text("version = '2'\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "dependency change"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "checkout", "-qb", "moved-main", recorded_base], check=True
    )
    (repo / "note.txt").write_text("after\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "advance main"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "merge", "-q", "--no-ff", "feature", "-m", "merge"], check=True
    )
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth=2", "--branch=moved-main", repo.as_uri(), str(shallow)],
        check=True,
    )
    missing = subprocess.run(
        ["git", "-C", str(shallow), "cat-file", "-e", recorded_base], capture_output=True
    )
    assert missing.returncode != 0
    for workflow in ("ci", "integration", "publish-skills-test", "zizmor"):
        source = (WORKFLOWS / f"{workflow}.yml").read_text(encoding="utf-8")
        command = re.search(r"changed=\$\((git diff [^)]+)\)", source).group(1)
        args = [recorded_base if item == "$BUDGET_BASE" else item for item in shlex.split(command)]
        result = subprocess.run(
            [args[0], "-C", str(shallow), *args[1:]], text=True, capture_output=True
        )
        assert result.returncode == 0, (workflow, result.stderr)
        assert result.stdout.splitlines() == ["pyproject.toml"]


def test_missing_budget_reports_an_actionable_error(tmp_path):
    budgets = tmp_path / "budgets.json"
    budgets.write_text("{}")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(budgets),
            "--workflow",
            "ci",
            "--job",
            "sample",
            "--name",
            "new variant",
            "--started",
            "100",
            "--run-started",
            "110",
            "--ended",
            "130",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert "ci/sample/new variant" in result.stdout
    assert "Traceback" not in result.stderr


def test_trusted_user_journey_reports_missing_budget(tmp_path):
    import os
    import textwrap

    source = (WORKFLOWS / "user-journey-test-required.yml").read_text(encoding="utf-8")
    check = source.split("      - name: Check this job's time budget\n", 1)[1]
    python = check.split("          python3 - <<'PY'\n", 1)[1].split("\n          PY", 1)[0]
    budget_dir = tmp_path / "budget-source" / ".github"
    budget_dir.mkdir(parents=True)
    (budget_dir / "ci-time-budgets.json").write_text("{}", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(python)],
        cwd=tmp_path,
        env={
            **os.environ,
            "BUDGET_JOB_STARTED": "100",
            "BUDGET_RUN_STARTED": "110",
            "BUDGET_ENDED": "130",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "::error::No time budget for user-journey-test-required" in result.stderr
    assert "Traceback" not in result.stderr


def test_trusted_gate_accounts_for_budget_checkout_in_setup():
    workflow = (WORKFLOWS / "user-journey-test-required.yml").read_text(encoding="utf-8")
    assert workflow.index("name: Read the PR's time budget") < workflow.index(
        "name: Require meaningful user-journey coverage"
    )
    assert workflow.index("name: Require meaningful user-journey coverage") < workflow.index(
        'echo "BUDGET_RUN_STARTED='
    )
    assert workflow.count('echo "BUDGET_RUN_STARTED=') == 1


def test_shards_share_one_budget_per_operating_system():
    budgets = json.loads(BUDGETS.read_text(encoding="utf-8"))["ci"]
    for job in ("unit-linux", "unit-windows"):
        values = list(budgets[job].values())
        assert values
        assert all(value == values[0] for value in values), job


def test_enforced_shard_limits_have_a_sufficient_pooled_sample():
    budgets = json.loads(BUDGETS.read_text(encoding="utf-8"))
    calibration = budgets["_unit_calibration"]
    assert len(set(calibration["run_ids"])) >= 20
    for job, os_name in (("unit-linux", "linux"), ("unit-windows", "windows")):
        data = calibration[os_name]
        assert data["samples"] >= 20
        for budget in budgets["ci"][job].values():
            for phase in ("setup", "run", "total"):
                p95 = data["p95"][phase]
                assert budget[phase] >= max(2 * p95, 1.15 * data["observed_max"][phase])


def test_windows_shard_budget_covers_recorded_runner_outlier():
    budgets = json.loads(BUDGETS.read_text(encoding="utf-8"))
    data = budgets["_unit_calibration"]["windows"]
    recent = data["recent_outlier_calibration"]
    assert data["samples"] >= 4096
    assert data["p50"]["run"] == 17
    assert data["p95"]["run"] <= data["p99"]["run"]
    assert recent["phase_margin"]["run"] >= 8
    assert len(set(recent["run_ids"])) >= 3
    assert recent["samples"] == 256
    assert recent["outlier_run"] in recent["run_ids"]
    assert recent["outlier_job"] == 139031483052
    assert recent["run_p99"] == 32
    assert recent["run_max"] == data["observed_max"]["run"] == 57
    assert recent["run_margin"] >= 8
    assert recent["reason"]
    for budget in budgets["ci"]["unit-windows"].values():
        assert budget["setup"] >= 60 and budget["run"] >= 65 and budget["total"] >= 85
        assert budget["run"] - recent["run_max"] == recent["run_margin"]
        assert all(budget[phase] >= data["observed_max"][phase] for phase in budget)


def test_every_enforced_nonshard_budget_cites_samples_and_headroom():
    budgets = json.loads(BUDGETS.read_text(encoding="utf-8"))
    calibration = budgets["_job_calibration"]
    for workflow, jobs in budgets.items():
        if workflow.startswith("_"):
            continue
        for job, variants in jobs.items():
            if workflow == "ci" and job in ("unit-linux", "unit-windows"):
                continue
            for name, budget in variants.items():
                entry = calibration["jobs"][f"{workflow}/{job}/{name}"]
                assert re.fullmatch(r"C\d+", entry["source_set"])
                assert 1 <= entry["distinct_runs"] <= entry["samples"]
                assert entry["limited_sample"] == (entry["samples"] < 20)
                for phase in ("setup", "run", "total"):
                    p95 = entry["p95"][phase]
                    assert budget[phase] >= max(2 * p95, 1.15 * entry["observed_max"][phase])

    gate = calibration["gate"]
    assert gate["samples"] >= 20
    assert re.fullmatch(r"C\d+", gate["source_set"])
    assert 20 <= gate["distinct_runs"] <= gate["samples"]
    source = (WORKFLOWS / "security-gate.yml").read_text(encoding="utf-8")
    limit = int(re.search(r'\[ "\$elapsed" -gt (\d+) \]', source).group(1))
    assert limit >= max(2 * gate["p95"], 1.15 * gate["observed_max"])


def test_all_budget_limits_cover_audited_phase_distributions():
    budgets = json.loads(BUDGETS.read_text(encoding="utf-8"))
    for job, system in (("unit-linux", "linux"), ("unit-windows", "windows")):
        entry = budgets["_unit_calibration"][system]
        for budget in budgets["ci"][job].values():
            for phase in budget:
                assert (
                    0
                    <= entry["p50"][phase]
                    <= entry["p95"][phase]
                    <= entry["p99"][phase]
                    <= entry["observed_max"][phase]
                )
                assert budget[phase] >= 1.15 * entry["observed_max"][phase]
    for workflow, jobs in budgets.items():
        if workflow.startswith("_"):
            continue
        for job, variants in jobs.items():
            if workflow == "ci" and job in ("unit-linux", "unit-windows"):
                continue
            for name, budget in variants.items():
                entry = budgets["_job_calibration"]["jobs"][f"{workflow}/{job}/{name}"]
                assert entry["distinct_runs"] >= 3
                for phase in budget:
                    assert (
                        0
                        <= entry["p50"][phase]
                        <= entry["p95"][phase]
                        <= entry["p99"][phase]
                        <= entry["observed_max"][phase]
                    )
                    assert budget[phase] >= 1.15 * entry["observed_max"][phase]
    gate = budgets["_job_calibration"]["gate"]
    assert gate["scope"] == "successful PR gates"
    assert gate["excluded_failed"] == 20
    assert gate["p50"] <= gate["p95"] <= gate["p99"] <= gate["observed_max"]


def test_pi_windows_budget_covers_observed_successful_test_run():
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(BUDGETS),
            "--workflow",
            "ci",
            "--job",
            "e2e-shards",
            "--name",
            "Agent launch tests · Pi · Windows",
            "--started",
            "100",
            "--run-started",
            "321",
            "--ended",
            "607",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "setup: 221s /" in result.stdout
    assert "run: 286s /" in result.stdout
    assert "total: 286s /" in result.stdout


def test_artifact_audit_budget_allows_observed_download_latency():
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(BUDGETS),
            "--workflow",
            "ci",
            "--job",
            "unit-test-times",
            "--name",
            "Unit test times",
            "--started",
            "100",
            "--run-started",
            "232",
            "--ended",
            "234",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(("run_seconds", "exit_code"), [(19, 0), (21, 1)])
def test_test_work_budget_excludes_setup_upload_and_runner_stalls(tmp_path, run_seconds, exit_code):
    budgets = tmp_path / "budgets.json"
    budgets.write_text(
        json.dumps({"ci": {"sample": {"sample": {"setup": 10, "run": 20, "total": 30}}}})
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(budgets),
            "--workflow",
            "ci",
            "--job",
            "sample",
            "--name",
            "sample",
            "--started",
            "100",
            "--run-started",
            "342",
            "--ended",
            "999",
            "--run-seconds",
            str(run_seconds),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == exit_code, result.stdout + result.stderr
    assert "setup: 242s / 10s" in result.stdout
    assert f"run: {run_seconds}s / 20s" in result.stdout
    assert f"total: {run_seconds}s / 30s" in result.stdout
    assert "::notice::" in result.stdout


@pytest.mark.parametrize("exit_code", [0, 7])
@pytest.mark.parametrize("event", ["pull_request", "issue_comment", "merge_group"])
def test_step_clock_accumulates_only_pr_work_and_preserves_failure(tmp_path, exit_code, event):
    bash = shutil.which("bash")
    assert bash is not None
    source = (WORKFLOWS / "ci.yml").read_text()
    step = source.split("name: Run every check and list each failure\n", 1)[1]
    body = step.split("        run: |\n", 1)[1].split("      - ", 1)[0]
    prefix = textwrap.dedent(body).split("failed=()", 1)[0]
    output = tmp_path / "env"
    result = subprocess.run(
        [bash, "-eo", "pipefail", "-c", prefix + f"echo executed\nexit {exit_code}\n"],
        cwd=ROOT if event == "pull_request" else tmp_path,
        env={
            **os.environ,
            "GITHUB_ENV": str(output),
            "GITHUB_EVENT_NAME": event,
            "BUDGET_RUN_SECONDS": "12.5",
            "BUDGET_PYTHON": sys.executable,
        },
        text=True,
        capture_output=True,
    )
    assert result.returncode == exit_code, result.stderr
    assert result.stdout.strip() == "executed"
    if event == "pull_request":
        key, value = output.read_text().strip().split("=")
        assert key == "BUDGET_RUN_SECONDS"
        assert float(value) >= 12.5
    else:
        assert not output.exists()


def test_windows_provisioning_uploads_timing_before_budget_check():
    job = _workflow_jobs("ci.yml")["windows-provisioning"]
    assert job.index("- *budget-setup-done") < job.index(
        "- name: Verify Windows timing diagnostics"
    )
    verify = job.split("- name: Verify Windows timing diagnostics", 1)[1].split("\n      - ", 1)[0]
    assert "./tests/mdm/windows-timing.Tests.ps1" in verify
    assert "BUDGET_RUN_SECONDS=$budgetSeconds" in verify
    assert job.count("UG_WINDOWS_TIMING_RUNNER: ${{ runner.name }}") == 2
    upload = job.split("- name: Upload Windows provisioning timing evidence", 1)[1].split(
        "\n      - ", 1
    )[0]
    synthetic = job.split("- name: Upload synthetic Windows timing self-test evidence", 1)[1].split(
        "\n      - ", 1
    )[0]
    assert (
        job.index("- name: Upload Windows provisioning timing evidence")
        < job.index("- name: Upload synthetic Windows timing self-test evidence")
        < job.index("- *budget-check")
    )
    for step in (upload, synthetic):
        assert "if: ${{ always() }}" in step
        assert "continue-on-error: true" in step
    assert "ug-windows-provisioning-timing-*.json" in upload
    assert "windows-timing-self-test-${{ github.run_attempt }}" in synthetic
    assert "ug-windows-timing-self-test.json" in synthetic


@pytest.mark.parametrize("event", ["pull_request", "issue_comment", "merge_group"])
@pytest.mark.parametrize("failure", ["exit", "native", "throw"])
def test_powershell_clock_preserves_native_exit_and_error_semantics(tmp_path, event, failure):
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    source = (WORKFLOWS / "ci.yml").read_text()
    step = source.split("name: Windows provisioning helpers (PowerShell 7)\n", 1)[1]
    body = textwrap.dedent(step.split("        run: |\n", 1)[1].split("\n      - ", 1)[0])
    command = {
        "exit": "exit 7",
        "native": '& $env:CLOCK_CHILD -c "import sys; sys.exit(7)"',
        "throw": 'throw "expected failure"',
    }[failure]
    body = body.replace("./tests/mdm/windows-provision.Tests.ps1", command)
    # These are the runner's native PowerShell preamble and exit-code suffix.
    body = "$ErrorActionPreference = 'stop'\n" + body
    body += "\nif (Test-Path variable:LASTEXITCODE) { exit $LASTEXITCODE }"
    output = tmp_path / "env"
    result = subprocess.run(
        [pwsh, "-NoLogo", "-NoProfile", "-Command", body],
        cwd=tmp_path,
        env={
            **os.environ,
            "CLOCK_CHILD": sys.executable,
            "GITHUB_ENV": str(output),
            "GITHUB_EVENT_NAME": event,
            "BUDGET_RUN_SECONDS": "12.5",
            "BUDGET_PYTHON": sys.executable,
        },
        text=True,
        capture_output=True,
    )
    assert result.returncode == (1 if failure == "throw" else 7), result.stdout + result.stderr
    if event == "pull_request":
        key, value = output.read_text(encoding="utf-8-sig").strip().split("=")
        assert key == "BUDGET_RUN_SECONDS"
        assert float(value) >= 12.5
    else:
        assert not output.exists()


@pytest.mark.parametrize(("seconds", "exit_code"), [(136.05, 0), (141, 1)])
def test_junit_clock_excludes_nested_setup_and_upload(tmp_path, seconds, exit_code):
    report = tmp_path / "junit.xml"
    report.write_text(f'<testsuites><testsuite time="{seconds}"/></testsuites>')
    budgets = tmp_path / "budgets.json"
    budgets.write_text(
        json.dumps({"ci": {"sample": {"sample": {"setup": 65, "run": 140, "total": 195}}}})
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(budgets),
            "--workflow",
            "ci",
            "--job",
            "sample",
            "--name",
            "sample",
            "--started",
            "100",
            "--run-started",
            "136",
            "--ended",
            "1000",
            "--run-seconds",
            "0",
            "--junit",
            str(report),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == exit_code, result.stdout + result.stderr
    assert f"run: {seconds:g}s / 140s" in result.stdout


@pytest.mark.parametrize("empty_report", [False, True])
def test_measured_job_without_test_work_evidence_fails(tmp_path, empty_report):
    report_args = []
    if empty_report:
        report = tmp_path / "junit.xml"
        report.write_text("<testsuites/>")
        report_args = ["--junit", str(report)]
    budgets = tmp_path / "budgets.json"
    budgets.write_text(
        json.dumps({"ci": {"sample": {"sample": {"setup": 10, "run": 20, "total": 30}}}})
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(budgets),
            "--workflow",
            "ci",
            "--job",
            "sample",
            "--name",
            "sample",
            "--started",
            "100",
            "--run-started",
            "110",
            "--ended",
            "999",
            "--run-seconds",
            "0",
            *report_args,
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "::error::No test-work timing evidence" in result.stdout


def test_trusted_user_journey_reports_a_skipped_test_clock(tmp_path):
    source = (WORKFLOWS / "user-journey-test-required.yml").read_text()
    check = source.split("      - name: Check this job's time budget\n", 1)[1]
    script = textwrap.dedent(check.split("        run: |\n", 1)[1])
    folder = tmp_path / "budget-source/.github"
    folder.mkdir(parents=True)
    (folder / "ci-time-budgets.json").write_text(
        json.dumps(
            {
                "user-journey-test-required": {
                    "require-user-journey-test": {
                        "User Journey Test Required": {"setup": 10, "run": 20, "total": 30}
                    }
                }
            }
        )
    )
    result = subprocess.run(
        [shutil.which("bash"), "-eu", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "BUDGET_JOB_STARTED": "100",
            "BUDGET_RUN_STARTED": "",
            "BUDGET_RUN_ENDED": "",
        },
        text=True,
        capture_output=True,
    )
    assert result.returncode == 1
    assert "::error::User-journey test clock is missing" in result.stdout
    assert "Traceback" not in result.stderr


def test_post_pytest_assertions_count_toward_the_work_limit(tmp_path):
    junit = tmp_path / "junit.xml"
    junit.write_text('<testsuites><testsuite time="40"/></testsuites>')
    report = tmp_path / "versions.json"
    report.write_text(json.dumps({"post_test_seconds": 20}))
    budgets = tmp_path / "budgets.json"
    budgets.write_text(
        json.dumps({"ci": {"sample": {"sample": {"setup": 100, "run": 50, "total": 80}}}})
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--budgets",
            str(budgets),
            "--workflow",
            "ci",
            "--job",
            "sample",
            "--name",
            "sample",
            "--started",
            "100",
            "--run-started",
            "200",
            "--ended",
            "1000",
            "--run-seconds",
            "0",
            "--junit",
            str(junit),
            "--integration-report",
            str(report),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "run: 60s / 50s" in result.stdout
    assert "run 60s > 50s" in result.stdout


def test_claude_mod_budget_uses_junit_outside_uv_setup():
    source = (WORKFLOWS / "ci.yml").read_text()
    job = source.split("\n  claude-mod:\n", 1)[1].split("\n  vscode-extension:\n", 1)[0]
    assert '--junitxml="$RUNNER_TEMP/junit.xml"' in job
    assert "budget_clock=" not in job


def test_claude_mod_halves_run_every_test_once_within_their_own_budgets():
    source = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    job = source.split("\n  claude-mod:\n", 1)[1].split("\n  vscode-extension:\n", 1)[0]
    versions = re.findall(r"'([^']+)'", re.search(r"claude-version: \[(.+)\]", job).group(1))
    assert re.findall(r"- claude-version: '(.+)'", job) == versions
    assert "        half: [1, 2]\n" in job
    assert "UG_NATIVE_SHARD: ${{ matrix.half }}/2\n" in job
    budgets = json.loads(BUDGETS.read_text(encoding="utf-8"))["ci"]["claude-mod"]
    assert set(budgets) == {f"Claude mod · {v} · {half}/2" for v in versions for half in (1, 2)}

    # This test runs in a unit-test shard, whose own settings must not reach the inner runs.
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith(("UG_", "PYTEST_"))
    }

    def collected(shard):
        command = [sys.executable, "-m", "pytest", "tests/native_claude", "--collect-only", "-q"]
        result = subprocess.run(
            [*command, "-n", "0"],
            cwd=ROOT,
            env={**environment, "UG_NATIVE_SHARD": shard},
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return [line for line in result.stdout.splitlines() if "::" in line]

    every, first, second = collected(""), collected("1/2"), collected("2/2")
    assert len(every) > 100
    assert sorted(first + second) == sorted(every)
    assert abs(len(first) - len(second)) <= 1
