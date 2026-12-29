"""Verify the template's real Git provenance check using a local upstream."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/azure-pipelines"


def git(root, *args):
    return subprocess.check_output(
        ["git", "-C", str(root), *args], text=True, stderr=subprocess.DEVNULL
    ).strip()


@pytest.mark.parametrize(
    "revision", ["ancestor", "main", "unmerged", "malformed", "mismatched-lock"]
)
def test_installer_accepts_only_upstream_main_history(tmp_path, revision):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-b", "main")

    def commit(message):
        git(
            upstream,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.com",
            "commit",
            "--allow-empty",
            "-m",
            message,
        )
        return git(upstream, "rev-parse", "HEAD")

    ancestor = commit("ancestor")
    main = commit("main")
    git(upstream, "checkout", "-b", "unmerged")
    unmerged = commit("not approved on main")
    git(upstream, "checkout", "main")
    template = yaml.safe_load((EXAMPLE / "steps.yml").read_text())
    script = next(step["bash"] for step in template["steps"] if "bash" in step)
    # Stop before dependency installation; exercise all real Git commands.
    assert "python -m venv" in script
    script = script.split("python -m venv")[0]
    assert "merge-base --is-ancestor" in script
    assert "checkout --detach" in script
    script = script.replace(
        "https://github.com/databricks/unity-gateway.git", str(upstream)
    )
    selected = {
        "ancestor": ancestor,
        "main": main,
        "unmerged": unmerged,
        "malformed": "not-a-sha",
        "mismatched-lock": main,
    }[revision]
    destination = tmp_path / "download"
    if revision == "unmerged":
        # The object must be available so removing the ancestry guard would
        # allow checkout and make this rejection test fail.
        destination.mkdir()
        git(destination, "init")
        git(destination, "fetch", str(upstream), "unmerged")
        git(destination, "cat-file", "-e", f"{selected}^{{commit}}")
    lock_revision = "0" * 40 if revision == "mismatched-lock" else selected
    (tmp_path / "requirements.lock").write_text(
        f"# Publisher commit: {lock_revision}\n"
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "PUBLISHER_COMMIT": selected,
            "PUBLISHER_ROOT": str(destination),
            "SOURCE_DIRECTORY": str(tmp_path),
            "REQUIREMENTS_FILE": "requirements.lock",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    if revision in {"ancestor", "main"}:
        assert result.returncode == 0, result.stderr
        assert git(destination, "rev-parse", "HEAD") == selected
    else:
        assert result.returncode != 0, result.stdout
        expected = {
            "malformed": "40-character commit SHA",
            "unmerged": "Publisher commit is not reachable from upstream main",
            "mismatched-lock": "Dependency lock does not match",
        }[revision]
        assert expected in result.stderr, result.stderr


@pytest.mark.parametrize("value", ["", "$(DATABRICKS_HOST)"])
def test_publish_step_names_missing_variables_without_echoing_values(tmp_path, value):
    template = yaml.safe_load((EXAMPLE / "steps.yml").read_text())
    script = next(
        step["bash"]
        for step in template["steps"]
        if step.get("displayName") == "Validate or publish skills"
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": os.environ["PATH"],
            "DRY_RUN": "false",
            "DATABRICKS_HOST": value,
            "DATABRICKS_CLIENT_SECRET": "private-data",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert "Missing pipeline variable: DATABRICKS_HOST" in result.stderr
    assert "private-data" not in result.stdout + result.stderr
