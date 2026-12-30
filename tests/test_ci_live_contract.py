"""Contract for PR live-suite scheduling and the required e2e rollup."""

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

CI = Path(__file__).resolve().parent.parent / ".github/workflows/ci.yml"


def _job(name):
    return re.split(
        r"\n  [a-z][a-z0-9-]*:\n", CI.read_text().split(f"\n  {name}:\n", 1)[1], maxsplit=1
    )[0]


def _condition(name, event, draft, gate="success", *, cancelled=False):
    expression = re.search(r"(?m)^    if: \$\{\{ (.+) }}$", _job(name)).group(1)
    for key, value in {
        "github.event_name": event,
        "github.event.pull_request.draft": draft,
        "needs.security-gate.result": gate,
        "cancelled()": cancelled,
        "always()": True,
    }.items():
        expression = expression.replace(key, repr(value))
    expression = expression.replace("&&", " and ").replace("||", " or ")
    expression = re.sub(r"!(?!=)", " not ", expression)
    tree = ast.parse(expression.strip(), mode="eval")
    assert all(
        isinstance(
            node,
            (
                ast.Expression,
                ast.BoolOp,
                ast.UnaryOp,
                ast.Compare,
                ast.Constant,
                ast.And,
                ast.Or,
                ast.Not,
                ast.Eq,
                ast.NotEq,
            ),
        )
        for node in ast.walk(tree)
    )
    return eval(compile(tree, "<workflow condition>", "eval"), {"__builtins__": {}})


def test_ci_subscriptions_cover_pr_queue_and_scheduled_main_checks():
    triggers = CI.read_text().split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert set(re.findall(r"(?m)^  ([a-z_]+):", triggers)) == {
        "pull_request",
        "merge_group",
        "schedule",
        "workflow_dispatch",
        "workflow_call",  # release.yml calls this workflow as the release gate
    }
    assert "cron: '5 * * * *'" in triggers
    assert (
        "types: [opened, synchronize, reopened, ready_for_review, converted_to_draft]" in triggers
    )


@pytest.mark.parametrize(
    "relative_path",
    [
        ".github/workflows/ci.yml",
        ".github/workflows/integration.yml",
        ".github/actions/live-steps/action.yml",
    ],
)
def test_ci_and_reused_steps_do_not_depend_on_push_events(relative_path):
    source = (CI.parents[2] / relative_path).read_text()
    assert not re.search(r"github\.event_name\s*==\s*['\"]push['\"]", source)


@pytest.mark.parametrize(
    ("event", "draft", "live"),
    [
        ("pull_request", True, False),
        ("pull_request", False, True),
        ("merge_group", False, False),
        ("schedule", False, True),
        ("workflow_dispatch", False, True),
    ],
)
@pytest.mark.parametrize("job", ["e2e-shards", "integration"])
def test_live_jobs_follow_readiness_and_leave_other_events_unchanged(job, event, draft, live):
    assert _condition(job, event, draft) is live


def test_fork_readiness_does_not_change_the_existing_job_conditions():
    for job in ("e2e-shards", "integration"):
        assert "head.repo" not in _job(job).split("\n    if:", 1)[1].split("\n", 1)[0]
        assert _condition(job, "pull_request", False)
        assert not _condition(job, "pull_request", True)


def test_converting_to_draft_cancels_the_prior_pull_request_run():
    concurrency = CI.read_text().split("\nconcurrency:\n", 1)[1].split("\njobs:\n", 1)[0]
    assert (
        # github.workflow is the caller's workflow name when ci.yml is called as a
        # reusable workflow (release.yml), so called runs get their own group.
        "group: ci-${{ github.event.pull_request.number || github.ref }}"
        "-${{ github.workflow }}-${{ github.event_name }}" in concurrency
    )
    assert "cancel-in-progress: ${{ github.event_name != 'schedule' }}" in concurrency
    assert not _condition("e2e-shards", "pull_request", True)
    assert not _condition("integration", "pull_request", True)


def test_live_jobs_remain_behind_security_gate():
    shards = _job("e2e-shards")
    # Also waits for quarantine-list, which fetches the list the shards download.
    assert re.search(r"needs: \[?security-gate\b", shards)
    condition = re.search(r"(?m)^    if: (.*)$", shards).group(1)
    # A status function removes GitHub's implicit success() guard on dependencies.
    assert not re.search(r"\b(?:always|cancelled|failure|success)\(", condition)
    assert re.search(r"needs: \[?security-gate\b", _job("integration"))
    assert not _condition("integration", "pull_request", False, "failure")


@pytest.mark.parametrize("cancelled", [False, True])
def test_merge_group_rollup_keeps_mains_cancellation_condition(cancelled):
    assert _condition("required-e2e", "merge_group", False, cancelled=cancelled) == (not cancelled)


def test_pr_rollup_evaluates_even_when_upstream_work_is_cancelled():
    assert _condition("required-e2e", "pull_request", False, cancelled=True)


@pytest.mark.skipif(os.name == "nt", reason="required-e2e runs on Linux")
@pytest.mark.parametrize("shards", ["success", "failure", "skipped", "cancelled"])
def test_agent_rollup_requires_every_shard(tmp_path, shards):
    agent = _job("e2e")
    assert "needs: [security-gate, e2e-shards]" in agent
    assert "needs.security-gate.result == 'success'" in agent
    script = textwrap.dedent(agent.split("        run: |\n", 1)[1].split("\n      - ", 1)[0])
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            **os.environ,
            "RESULT": shards,
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_ENV": str(tmp_path / "env"),
            "BUDGET_PYTHON": sys.executable,
        },
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert (result.returncode == 0) is (shards == "success")


@pytest.mark.skipif(os.name == "nt", reason="required-e2e runs on Linux")
@pytest.mark.parametrize("gate", ["success", "failure", "cancelled", "skipped"])
@pytest.mark.parametrize("agent", ["success", "failure", "cancelled", "skipped"])
@pytest.mark.parametrize("integration", ["success", "failure", "cancelled", "skipped"])
@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_required_rollup_fails_closed(tmp_path, event, gate, agent, integration):
    required = _job("required-e2e")
    assert "needs: [security-gate, e2e, integration]" in required
    assert (
        "if: ${{ always() && (github.event_name == 'pull_request' || !cancelled()) }}" in required
    )
    script = textwrap.dedent(required.split("        run: |\n", 1)[1].split("\n      - ", 1)[0])
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            **os.environ,
            "EVENT_NAME": event,
            "GITHUB_EVENT_NAME": event,
            "GITHUB_ENV": str(tmp_path / "env"),
            "BUDGET_PYTHON": sys.executable,
            "GATE_RESULT": gate,
            "RESULT": agent,
            "INTEGRATION_RESULT": integration,
        },
        capture_output=True,
        timeout=10,
        check=False,
    )
    # The gate must succeed on every event; on merge_group the e2e and integration
    # results are skipped by design and only the gate still fails the rollup.
    assert (result.returncode == 0) is (
        gate == "success" and (event == "merge_group" or agent == integration == "success")
    )


@pytest.mark.skipif(os.name == "nt", reason="required-tests runs on Linux")
@pytest.mark.parametrize("gate", ["success", "failure", "cancelled", "skipped"])
def test_required_tests_rollup_requires_the_security_gate(tmp_path, gate):
    required = _job("required-tests")
    assert (
        "needs: [security-gate, checks, unit-linux, unit-windows, unit-test-times, "
        "windows-provisioning, vscode-extension, cursor-cli-e2e]" in required
    )
    script = textwrap.dedent(required.split("        run: |", 1)[1].split("\n      - ", 1)[0])
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            **os.environ,
            "GATE_RESULT": gate,
            "LINT_RESULT": "success",
            "RESULT": "success",
            "WINDOWS_RESULT": "success",
            "PROVISIONING_RESULT": "success",
            "VSCODE_EXTENSION_RESULT": "success",
            "CURSOR_CLI_RESULT": "success",
            "COVERAGE_RESULT": "success",
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_ENV": str(tmp_path / "env"),
            "BUDGET_PYTHON": sys.executable,
        },
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert (result.returncode == 0) is (gate == "success")


@pytest.mark.skipif(os.name == "nt", reason="Exercises the CI Bash installer on Linux")
@pytest.mark.parametrize(
    ("runner_os", "agent", "native_exit"),
    [
        ("Windows", "codex", 0),
        ("Windows", "codex", 9),
        ("Linux", "codex", 0),
        ("Windows", "claude", 0),
    ],
)
def test_windows_codex_requires_matching_native_payload(tmp_path, runner_os, agent, native_exit):
    if not shutil.which("node") and not os.environ.get("CI"):
        pytest.skip("needs Node to parse the Codex manifest")
    assert shutil.which("node"), "CI installer contract requires Node"
    package = "@openai/codex" if agent == "codex" else "@anthropic-ai/claude-code"
    root = tmp_path / "npm-root"
    metadata = root / "@openai/codex/package.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(
        json.dumps(
            {
                "optionalDependencies": {
                    f"@openai/codex-win32-{arch}": f"npm:@openai/codex@1.2.3-win32-{arch}"
                    for arch in ("x64", "arm64")
                }
            }
        )
    )
    step = _job("e2e-shards").split("name: Install the shard's agent CLI\n", 1)[1]
    body = textwrap.dedent(step.split("        run: |\n", 1)[1].split("      - ", 1)[0])
    # npm and the agent are external boundaries; Node parses the real manifest input.
    commands = """
npm() {
  printf '%s\n' "$*" >> "$CALLS"
  if [ "$1" = root ]; then printf '%s\n' "$NPM_ROOT"; fi
  if [[ "$3" = @openai/codex-win32-* ]]; then return "$NATIVE_EXIT"; fi
}
codex() { touch "$VERSION_CALLED"; printf 'codex 1.2.3\n'; }
claude() { touch "$VERSION_CALLED"; printf 'claude 1.2.3\n'; }
"""
    calls = tmp_path / "calls"
    version_called = tmp_path / "version-called"
    result = subprocess.run(
        ["/bin/bash", "-eo", "pipefail", "-c", commands + body],
        env={
            **os.environ,
            "RUNNER_OS": runner_os,
            "AGENT_BINARY": agent,
            "AGENT_PACKAGE": package,
            "NPM_ROOT": str(root),
            "NATIVE_EXIT": str(native_exit),
            "CALLS": str(calls),
            "VERSION_CALLED": str(version_called),
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == native_exit, result.stderr
    expected = [f"install -g {package}"]
    if runner_os == "Windows" and agent == "codex":
        arch = subprocess.check_output(["node", "-p", "process.arch"], text=True).strip()
        expected += [
            "root -g",
            f"install -g @openai/codex-win32-{arch}@npm:@openai/codex@1.2.3-win32-{arch}",
        ]
    assert calls.read_text().splitlines() == expected
    assert version_called.exists() is (native_exit == 0)


def _sparse_checkout_filters(text):
    # shortcut: only block-style with mappings are supported; use a YAML parser if that changes.
    assert not re.search(r"(?m)^\s*with:[ \t]*[^\s#]", text)
    blocks = re.findall(
        r"(?m)^([ ]*)with:[ \t]*(?:#.*)?\n((?:(?:\1[ ]+[^\n]*|[ ]*)\n)*)", text + "\n"
    )
    filters = []
    for indent, block in blocks:
        inputs = dict(re.findall(rf"(?m)^{indent}  ([\w-]+):[ \t]*([^\n]*)", block))
        if "sparse-checkout" in inputs:
            filters.append(inputs.get("filter", "").split("#", 1)[0].strip().strip("'\""))
    assert len(filters) == len(re.findall(r"(?m)^\s*sparse-checkout:", text))
    return filters


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "with:\n  filter: blob:limit=10m\n  sparse-checkout: .github/actions\n",
            ["blob:limit=10m"],
        ),
        (
            "with:\n  sparse-checkout: |\n    tests\n  filter: 'blob:limit=10m'\n",
            ["blob:limit=10m"],
        ),
        ("with:\n  sparse-checkout: tests\nwith:\n  filter: blob:limit=10m\n", [""]),
        ("with:\n  filter: blob:none\n  sparse-checkout: tests\n", ["blob:none"]),
    ],
)
def test_sparse_checkout_filters_are_scoped_to_each_with_mapping(text, expected):
    assert _sparse_checkout_filters(text) == expected


def test_checkouts_fetch_blobs_in_the_checkout_request_not_lazily():
    github = CI.parents[2] / ".github"
    paths = [*github.glob("workflows/*.yml"), *github.glob("workflows/*.yaml")]
    paths += [*github.glob("actions/**/action.yml"), *github.glob("actions/**/action.yaml")]
    assert paths
    for path in sorted(paths):
        text = path.read_text()
        assert not re.search(r"filter:\s*['\"]?blob:none", text), path
        assert all(value == "blob:limit=10m" for value in _sparse_checkout_filters(text)), path
