"""Live `ug cloud` journeys against a real Databricks Sandbox.

Each test drives the installed `ug` as a subprocess and asserts on what a user can observe: exit
status, the agent's stdout, the launcher's stderr lines, and the workspace's Sandbox list. Nothing
is faked and no application code is imported. They create billable Sandboxes, so they run only
when `UG_CLOUD_IT_PROFILE` names a Databricks CLI profile (see README.md).

Assertions avoid the preview banner and the launcher's progress wording where a stable signal
exists: the `Sandbox: <id>` / `Deleted Sandbox <id>.` / `Sandbox ug <version> (<how>)` lines, the
`UG_CLOUD_TIMING` summary and the remote ug's own reported version.
"""

from __future__ import annotations

import json
import os
import re
import secrets

import pytest

from .support import fresh_token

pytestmark = pytest.mark.cloud_sandbox

RELEASE = os.environ.get("UG_CLOUD_IT_RELEASE", "0.2.5")
REPORTED_SANDBOX = re.compile(r"^Sandbox: (\S+)\s*$", re.MULTILINE)
SANDBOX_UG = re.compile(r"^Sandbox ug (\S+) \((.+)\)\s*$", re.MULTILINE)
TIMINGS = re.compile(r"^Timings: (.+)$", re.MULTILINE)


def compute_task() -> tuple[str, str]:
    """A prompt whose answer exists only in the computation: the operands are not summed in it."""
    a, b = secrets.randbelow(900) + 100, secrets.randbelow(900) + 100
    prompt = (
        f"Use Python to compute sum([10,20,30]) * {a} + {b}. "
        "Reply with only the result as ANSWER=<number>."
    )
    return prompt, f"ANSWER={60 * a + b}"


def claude_tail(prompt: str) -> list[str]:
    return ["claude", "-p", prompt, "--allowedTools", "Bash"]


def codex_tail(prompt: str) -> list[str]:
    return ["codex", "exec", "--skip-git-repo-check", prompt]


def phases(stderr: str) -> dict[str, float]:
    match = TIMINGS.search(stderr)
    assert match, f"UG_CLOUD_TIMING summary missing from stderr:\n{stderr[-800:]}"
    found = {}
    for part in match[1].split(" · "):
        name, _, seconds = part.rpartition(" ")
        found[name] = float(seconds.removesuffix("s"))
    return found


def sandbox_ug_line(stderr: str) -> tuple[str, str]:
    match = SANDBOX_UG.search(stderr)
    assert match, f"no 'Sandbox ug <version> (<how>)' line in stderr:\n{stderr[-800:]}"
    return match[1], match[2]


def remote_version(sandbox_exec, sandbox_id: str, executable: str) -> str:
    result = sandbox_exec(sandbox_id, f"{executable} --version")
    assert result.returncode == 0, result.tail()
    return result.stdout.strip().splitlines()[-1].strip()


def test_ug_cloud_list_shows_a_sandbox(cloud, shared_sandbox):
    """Scenario: a user lists their Sandboxes with an explicit profile.

    Expected: the command succeeds and names a Sandbox this run created, so the listing is
    the real workspace's and not a placeholder.
    """
    result = cloud("list", timeout=120)
    assert result.returncode == 0, result.tail()
    assert shared_sandbox in result.stdout + result.stderr, result.tail()


def test_ug_cloud_claude_headless_round_trip(cloud, ledger):
    """Scenario: `ug cloud claude -p` creates a Sandbox, runs a task in it and returns.

    Expected: exit 0 with the computed answer on stdout (launcher diagnostics stay on stderr),
    the Sandbox it created is reported, deleted, and absent from the workspace list, which is
    otherwise unchanged from before the launch.
    """
    prompt, answer = compute_task()
    before = ledger.listing()
    result = cloud(*claude_tail(prompt))
    assert result.returncode == 0, result.tail()
    assert answer in result.stdout, result.tail()
    assert "Sandbox:" not in result.stdout, "launcher diagnostics leaked onto stdout"
    created = REPORTED_SANDBOX.search(result.stderr)
    assert created, result.tail()
    sandbox_id = created[1]
    assert sandbox_id not in before
    assert f"Deleted Sandbox {sandbox_id}." in result.stderr, result.tail()
    after = ledger.listing()
    assert sandbox_id not in after
    assert set(after) == set(before), f"Sandbox list changed: {set(after) ^ set(before)}"
    assert {"create", "agent", "delete"} <= phases(result.stderr).keys()


def test_ug_cloud_failed_headless_task_deletes_its_sandbox(cloud, ledger):
    """Scenario: a headless launch whose agent rejects its arguments.

    Expected: a nonzero exit, and the Sandbox this launch created is still deleted.
    """
    result = cloud("claude", "--cloud-test-invalid-flag", "-p", "Reply OK")
    created = REPORTED_SANDBOX.search(result.stderr)
    assert created, result.tail()
    sandbox_id = created[1]
    assert result.returncode != 0, result.tail()
    assert f"Deleted Sandbox {sandbox_id}." in result.stderr, result.tail()
    assert sandbox_id not in ledger.listing()


def test_ug_cloud_auto_ug_version(cloud, shared_sandbox, sandbox_exec, local_ug_version):
    """Scenario: the default `--ug-version auto` on a reused Sandbox.

    Expected: the task completes, and stderr says which ug ran. Either the image's own ug was used
    (nothing installed), or a ug matching this machine's was installed (or already matched) and
    the Sandbox's `~/.local/bin/ug` reports this machine's version.
    """
    prompt, answer = compute_task()
    result = cloud("--ug-version", "auto", "--id", shared_sandbox, *claude_tail(prompt))
    assert result.returncode == 0, result.tail()
    assert answer in result.stdout, result.tail()
    version, how = sandbox_ug_line(result.stderr)
    timings = phases(result.stderr)
    assert "probe" in timings, "auto mode must probe the image's ug first"
    # "from image" is a valid outcome once the image's ug can report its config; nothing to compare.
    if how != "from image":
        assert how.startswith(("installed", "already matched")), how
        assert version == local_ug_version, (version, local_ug_version)
        assert remote_version(sandbox_exec, shared_sandbox, "~/.local/bin/ug") == version


def test_ug_cloud_release_ug_version(cloud, shared_sandbox, sandbox_exec):
    """Scenario: `--ug-version <release>` pins the Sandbox's ug to a published release.

    Expected: the task completes, stderr names exactly that release, and the Sandbox's own
    `ug --version` independently reports it.
    """
    prompt, answer = compute_task()
    result = cloud("--ug-version", RELEASE, "--id", shared_sandbox, *claude_tail(prompt))
    assert result.returncode == 0, result.tail()
    assert answer in result.stdout, result.tail()
    version, how = sandbox_ug_line(result.stderr)
    assert version == RELEASE, (version, how)
    assert how in (f"installed {RELEASE}", "already matched"), how
    assert remote_version(sandbox_exec, shared_sandbox, "~/.local/bin/ug") == RELEASE


def test_ug_cloud_image_ug_version(cloud, shared_sandbox):
    """Scenario: `--ug-version image` runs only the Sandbox image's own ug.

    Expected: nothing is installed. Either the launch works and says the ug is from the image, or
    it is refused before the agent starts with a message that tells the user what to change.
    """
    prompt, answer = compute_task()
    result = cloud("--ug-version", "image", "--id", shared_sandbox, *claude_tail(prompt))
    if result.returncode == 0:
        _, how = sandbox_ug_line(result.stderr)
        assert how == "from image", how
        assert answer in result.stdout, result.tail()
    else:
        assert "Launch refused before the agent started" in result.stderr, result.tail()
        assert "--ug-version" in result.stderr, result.tail()
        assert answer not in result.stdout


def test_ug_cloud_config_agrees_with_this_machine(
    cloud, shared_sandbox, sandbox_exec, workspace_host
):
    """Scenario: the launcher compares the workspace config the Sandbox applies with this machine's.

    Expected: the launch is not refused for a config mismatch. When the workspace publishes a
    coding agent config, the Sandbox's own probe reports its revision and ug says the Sandbox
    "matches local" with that revision. A workspace that publishes none leaves both sides without
    one, which this test also accepts and does not claim to cover revision equality for.
    """
    prompt, answer = compute_task()
    result = cloud("--id", shared_sandbox, *claude_tail(prompt))
    assert result.returncode == 0, result.tail()
    assert answer in result.stdout, result.tail()
    assert "Launch refused" not in result.stderr, result.tail()
    probe = sandbox_exec(
        shared_sandbox,
        f'PATH="$HOME/.local/bin:$PATH" ug cloud-probe {workspace_host}',
    )
    assert probe.returncode == 0, probe.tail()
    status = json.loads(probe.stdout.strip().splitlines()[-1])
    assert "cac" in status, "the Sandbox's ug cannot report its coding agent config"
    receipt = status["cac"]
    if receipt is None:
        assert "matches local" not in result.stderr, result.tail()
        assert not status.get("cac_error") or "authentication" in status["cac_error"]
    else:
        assert "matches local" in result.stderr, result.tail()
        assert receipt["update_time"] in result.stderr, result.tail()


def test_ug_cloud_codex_headless_round_trip(cloud, shared_sandbox):
    """Scenario: `ug cloud codex exec` runs a task headlessly in a reused Sandbox.

    Expected: exit 0 and the computed answer on stdout, with the Sandbox left in place because
    this launch did not create it. Skipped only when the workspace config does not enable Codex.
    """
    prompt, answer = compute_task()
    result = cloud("--id", shared_sandbox, *codex_tail(prompt))
    if "doesn't enable Codex" in result.stderr:
        pytest.skip("the workspace's coding agent config does not enable Codex")
    assert result.returncode == 0, result.tail()
    assert answer in result.stdout, result.tail()
    assert "Deleted Sandbox" not in result.stderr


def test_ug_cloud_kept_sandbox_lifecycle(cloud, ledger):
    """Scenario: reuse a Sandbox with `--id`, decline a delete, then delete it with `--yes`.

    Expected: the reused Sandbox survives its headless run, stays when the confirmation is
    declined, and `ug cloud delete --yes` removes it from the workspace.
    """
    sandbox_id = ledger.create(f"ug-cloud-it-lifecycle-{fresh_token()}")
    prompt, answer = compute_task()
    run = cloud("--id", sandbox_id, *claude_tail(prompt))
    assert run.returncode == 0, run.tail()
    assert answer in run.stdout, run.tail()
    assert f"Sandbox retained: {sandbox_id}" in run.stderr, run.tail()
    assert sandbox_id in ledger.listing()

    declined = cloud("delete", sandbox_id, stdin="n\n", timeout=120)
    assert declined.returncode == 0, declined.tail()
    assert "Not deleted." in declined.stderr + declined.stdout, declined.tail()
    assert sandbox_id in ledger.listing()

    deleted = cloud("delete", sandbox_id, "--yes", timeout=300)
    assert deleted.returncode == 0, deleted.tail()
    assert sandbox_id not in ledger.listing()


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_prompt_resumes_from_an_empty_client_home(
    cloud, agent, ledger, tmp_path, profile, ug_binary
):
    """Leave the submitting process, reconnect by ID and continue the same conversation."""
    import time
    from pathlib import Path

    import pexpect

    from .support import cloud_environment

    a, b = secrets.randbelow(900) + 100, secrets.randbelow(900) + 100
    source = Path(os.getenv("UG_CLOUD_IT_DATABRICKS_CONFIG") or "~/.databrickscfg").expanduser()
    client = cloud_environment(tmp_path, profile, source)
    client.update(TERM="xterm-256color", PROMPT_TOOLKIT_NO_CPR="1")
    submitted = cloud(agent, f"Calculate {a} + {b}. Reply only ANSWER=<number>. Do not use tools.")
    created = REPORTED_SANDBOX.search(submitted.stderr)
    assert created and created[1] not in ledger.before, submitted.tail()
    sid = created[1]
    try:
        assert submitted.returncode == 0, submitted.tail()
        session = submitted.stdout.strip()
        assert re.fullmatch(r"[0-9a-f]{32}", session), submitted.tail()
        assert sid in ledger.listing()
        with pexpect.spawn(
            ug_binary,
            ["cloud", "--profile", profile, "resume", session],
            env=client,
            encoding="utf-8",
            codec_errors="replace",
            timeout=180,
            dimensions=(44, 162),
        ) as child:
            child.expect_exact("Session ID: " + session)

            # Terminal redraws may interleave escape sequences with streamed output.
            # Check the final screen if the raw byte stream never contained a whole line.
            def expect_answer(answer):
                if child.expect_exact([answer, pexpect.TIMEOUT], timeout=60) == 0:
                    return
                pane = ledger.databricks(
                    "sandbox",
                    "ssh",
                    sid,
                    "--",
                    "bash",
                    "-lc",
                    'export TMUX_TMPDIR="$HOME/.ug-cloud"; '
                    f"tmux -u -L ug-cloud-{session} -f /dev/null capture-pane -p -S -70 -t agent",
                )
                assert pane.returncode == 0 and answer in pane.stdout, "Expected answer missing"

            expect_answer(f"ANSWER={a + b}")
            child.send(
                "Add 123 to your previous answer. Reply only TOTAL=<number>. Do not use tools."
            )
            time.sleep(0.6)  # Send Enter after the TUI's paste detection interval.
            child.send("\r")
            expect_answer(f"TOTAL={a + b + 123}")
    finally:
        # Delete through UG so the persistent session's workspace bookmarks go too.
        if sid in ledger.listing():
            deleted = cloud("delete", sid, "--yes", timeout=300)
            assert deleted.returncode == 0, deleted.tail()
            assert sid not in ledger.listing()
