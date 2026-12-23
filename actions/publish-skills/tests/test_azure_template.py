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


@pytest.mark.parametrize("revision", ["ancestor", "main", "unmerged", "malformed"])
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
    script = script.split("python -m venv")[0]
    script = script.replace(
        "https://github.com/databricks/unity-gateway.git", str(upstream)
    )
    selected = {
        "ancestor": ancestor,
        "main": main,
        "unmerged": unmerged,
        "malformed": "not-a-sha",
    }[revision]
    destination = tmp_path / "download"
    result = subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "PUBLISHER_COMMIT": selected,
            "PUBLISHER_ROOT": str(destination),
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
