"""CUJ: `ug configure` sets up Copilot Chat in VS Code so its first launch lists the models."""

import json
import os
import sys
import zipfile

import pytest

from tests.owners import TestOwner

pytestmark = [pytest.mark.live, pytest.mark.copilot]

# Stands in for `code` with no VS Code running: records each call and keeps the package ug installs.
FAKE_CODE = """import os, shutil, sys
directory = os.environ["UG_TEST_CODE_DIR"]
with open(os.path.join(directory, "calls"), "a", encoding="utf-8") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:2] == ["--install-extension"]:
    shutil.copy(sys.argv[2], os.path.join(directory, "installed.vsix"))
"""


def _install_fake_code(directory):
    """Lay out `directory` as a desktop VS Code app, since configure skips any other `code`."""
    (directory / "product.json").write_text(
        json.dumps({"nameShort": "Code", "nameLong": "Visual Studio Code", "version": "1.200.0"}),
        encoding="utf-8",
    )
    bin_dir = directory / "bin"
    bin_dir.mkdir()
    script = directory / "fake_code.py"
    script.write_text(FAKE_CODE, encoding="utf-8")
    if os.name == "nt":
        (bin_dir / "code.cmd").write_text(
            f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8"
        )
        return
    code = bin_dir / "code"
    code.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{script}' \"$@\"\n", encoding="utf-8")
    code.chmod(0o755)


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.owner(test_owner=TestOwner.XI_DB)
def test_ug_configure_installs_the_extension_build_that_refreshes_its_models(
    live_session, workspace
):
    """Scenario: with a stand-in `code` command on PATH, run `ug configure --agents copilot`.

    Expected: configure force-installs the extension with the workspace's models, the installed
    bundle is the build that reports its models to VS Code and offers to turn Copilot Chat on (the
    window behavior itself is covered by vscode-extension/test), and the next steps say to quit
    VS Code fully.
    """
    session = live_session
    code_dir = session.cwd / "fake-code"
    code_dir.mkdir()
    _install_fake_code(code_dir)
    session.env["UG_TEST_CODE_DIR"] = str(code_dir)
    session.env["PATH"] = f"{code_dir / 'bin'}{os.pathsep}{session.env['PATH']}"

    result = session.run(
        "configure",
        "--agents",
        "copilot",
        "--workspace",
        workspace,
        "--skip-validate",
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
    )

    output = _flat(result.stdout)
    assert "VS Code extension: installed databricks.unity-gateway" in output, result.stdout
    restart = (
        "In VS Code: quit VS Code with Cmd+Q, even if no window is open, and open it again, then"
        if sys.platform == "darwin"
        else "In VS Code: close every VS Code window and open VS Code again, then"
    )
    assert restart in output, result.stdout
    assert "If VS Code is open" not in output, result.stdout
    calls = (code_dir / "calls").read_text(encoding="utf-8").splitlines()
    installs = [call.split() for call in calls if call.startswith("--install-extension ")]
    assert len(installs) == 1 and installs[0][-1] == "--force", calls
    with zipfile.ZipFile(code_dir / "installed.vsix") as vsix:
        config = json.loads(vsix.read("extension/ug-config.json"))
        bundle = vsix.read("extension/out/extension.js").decode()
    assert config["workspace"] == workspace.rstrip("/")
    assert config["models"], config
    assert "onDidChangeLanguageModelChatInformation" in bundle
    assert "workbench.action.chat.manage" in bundle
    assert "modelSelector" in bundle
