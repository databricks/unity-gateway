"""CUJs: configure Codex through ug, then use its real interactive session."""

import tomllib
from pathlib import Path

import pytest
from utils.constants import CODEX_TEST_MODEL
from utils.evidence import FileTask, assert_completed_task_model
from utils.terminal import AgentTerminal, ConfigureTerminal

from tests.owners import TestOwner

pytestmark = [pytest.mark.live, pytest.mark.tui, pytest.mark.codex]


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
@pytest.mark.smoke
def test_ug_configure_codex_databricks(live_session, workspace):
    """Scenario: configure Codex with Databricks Hosted and use its TUI.

    Expected: configure succeeds, Codex returns a file value through the real
    gateway, exits normally, and can reopen the configuration ug created.
    The generated auth helper uses ug and prints only the supplied bearer.
    Optional AI Tools are disabled; the selected agent version is kept pinned.
    """
    session = live_session
    task = FileTask(session)

    session.run(
        "configure",
        "--agents",
        "codex",
        "--workspace",
        workspace,
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
        timeout=240,
    )
    assert not session.workspace_state().get("provider_services", {}).get("codex")
    # Astra is Codex's current default, but it is heavily rate-limited. Pin a
    # different model so this test validates ug rather than Astra capacity.
    command = [str(session.binary), "codex", "--", "--model", CODEX_TEST_MODEL]

    config = tomllib.loads((session.home / ".codex/ucode.config.toml").read_text())
    helper = config["model_providers"][config["model_provider"]]["auth"]
    assert Path(helper["command"]).with_suffix("") == session.binary.with_name("ug")
    assert helper["args"][0] == "auth-token"
    token_result = session.run(
        *helper["args"], binary=helper["command"], strip_ansi=False, timeout=30
    )
    assert token_result.stdout == "<redacted>\n"
    assert token_result.stderr == ""

    with AgentTerminal(session, "codex", command, "first-session") as tui:
        tui.boot()
        tui.submit(task.prompt)
        tui.wait_for_task(task)
        tui.exit_normally()
    task.assert_completed(session, "codex")
    session.assert_not_routed()

    with AgentTerminal(session, "codex", command, "reopen") as tui:
        tui.boot()
        tui.check_input_and_exit()


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_ug_configure_codex_openai_mps(
    live_session, workspace, codex_provider, codex_provider_model
):
    """Scenario: choose the real OpenAI MPS in ug configure's provider picker.

    Expected: ug saves that provider, and launching Codex without --provider
    uses the saved choice with one of its allowed models to complete a
    file-reading task and exit normally.
    """
    session = live_session
    task = FileTask(session)

    command = [
        str(session.binary),
        "configure",
        "--workspace",
        workspace,
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
    ]
    with ConfigureTerminal(session, "codex", command, "configure-provider") as configure:
        configure.select_agent("Codex")
        configure.choose("How should Codex get its models?", "External Models")
        configure.choose("Select a model provider service:", codex_provider)
        configure.finish(timeout=240)
    assert session.workspace_state()["provider_services"]["codex"] == codex_provider
    assert codex_provider in session.run("status").stdout

    command = [str(session.binary), "codex", "--", "--model", codex_provider_model]
    with AgentTerminal(session, "codex", command, "provider-session") as tui:
        tui.boot()
        tui.submit(task.prompt)
        tui.wait_for_task(task, timeout=300)
        tui.exit_normally()
    task.assert_completed(session, "codex")
    session.assert_not_routed()


def _run_codex_openai_dialect_mps_cuj(session, workspace, provider, model, label):
    """Configure Codex through an OpenAI-dialect MPS, then complete a task on one of its models.

    Azure OpenAI and Microsoft Foundry both speak the OpenAI dialect the gateway fronts for Codex,
    so the CUJ is identical apart from which MPS the picker selects. Codex always sends
    `reasoning.effort`, so a completed task also proves two things a plain routing check would miss:
    the provider-type allowlist accepts the MPS's type for Codex, and the backing deployment is
    reasoning-capable (a non-reasoning model 400s the request's `reasoning.effort`).
    """
    task = FileTask(session)

    command = [
        str(session.binary),
        "configure",
        "--workspace",
        workspace,
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
    ]
    with ConfigureTerminal(session, "codex", command, f"configure-{label}-provider") as configure:
        configure.select_agent("Codex")
        configure.choose("How should Codex get its models?", "External Models")
        configure.choose("Select a model provider service:", provider)
        configure.finish(timeout=240)
    assert session.workspace_state()["provider_services"]["codex"] == provider
    assert provider in session.run("status").stdout

    command = [str(session.binary), "codex", "--", "--model", model]
    with AgentTerminal(session, "codex", command, f"{label}-provider-session") as tui:
        tui.boot()
        tui.submit(task.prompt)
        tui.wait_for_task(task, timeout=300)
        tui.exit_normally()
    task.assert_completed(session, "codex")
    assert_completed_task_model(session, "codex", task.value, model)
    session.assert_not_routed()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_ug_configure_codex_azure_openai_mps(
    live_session, workspace, codex_azure_provider, codex_azure_provider_model
):
    """Scenario: select an Azure OpenAI (`azure_openai`) MPS in ug configure's picker for Codex.

    Expected: ug saves the provider and a real Codex session completes a file task on one of its
    reasoning-capable models (see _run_codex_openai_dialect_mps_cuj).
    """
    _run_codex_openai_dialect_mps_cuj(
        live_session, workspace, codex_azure_provider, codex_azure_provider_model, "azure"
    )


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_ug_configure_codex_foundry_mps(
    live_session, workspace, codex_foundry_provider, codex_foundry_provider_model
):
    """Scenario: select a Microsoft Foundry (`microsoft_foundry`) MPS in ug configure's picker.

    Expected: ug saves the provider and a real Codex session completes a file task, exercising the
    `microsoft_foundry` allowlist entry for Codex. Foundry speaks the same OpenAI dialect as Azure
    OpenAI, so this reuses the Azure CUJ (see _run_codex_openai_dialect_mps_cuj).
    """
    _run_codex_openai_dialect_mps_cuj(
        live_session, workspace, codex_foundry_provider, codex_foundry_provider_model, "foundry"
    )


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.usefixtures("unmanaged_workspace")
def test_ug_configure_codex_custom_azure_openai_mps(
    live_session, workspace, codex_custom_provider, codex_custom_provider_model
):
    """Scenario: select a custom Azure OpenAI MPS in ug configure, then launch Codex.

    Expected: the real picker saves the provider. Codex uses it without --provider,
    completes a TUI file-reading task on the selected deployment, returns the unknown
    file value, and exits normally without smart routing.
    """
    session = live_session
    task = FileTask(session)
    session.record("model.json", {"model": codex_custom_provider_model})
    command = [
        str(session.binary),
        "configure",
        "--workspace",
        workspace,
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
    ]
    with ConfigureTerminal(session, "codex", command, "configure-custom-provider") as configure:
        configure.select_agent("Codex")
        configure.choose("How should Codex get its models?", "External Models")
        configure.choose("Select a model provider service:", codex_custom_provider)
        configure.finish(timeout=240)
    assert session.workspace_state()["provider_services"]["codex"] == codex_custom_provider
    assert codex_custom_provider in session.run("status").stdout

    command = [str(session.binary), "codex", "--", "--model", codex_custom_provider_model]
    with AgentTerminal(session, "codex", command, "custom-provider-session") as tui:
        tui.boot()
        tui.submit(task.prompt)
        tui.wait_for_task(task, timeout=300)
        tui.exit_normally()
    task.assert_completed(session, "codex")
    assert_completed_task_model(session, "codex", task.value, codex_custom_provider_model)
    session.assert_not_routed()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.usefixtures("unmanaged_workspace")
def test_ug_configure_codex_bedrock_runtime_mps(
    live_session, workspace, codex_bedrock_runtime_provider, codex_bedrock_runtime_model
):
    """Scenario: select the Bedrock Runtime MPS in ug configure, then launch Codex on GPT-5.6.

    Expected: ug saves the provider, and an interactive launch without --provider completes
    a file-reading task on the selected inference profile, exits normally, and leaves routing off.
    """
    session = live_session
    task = FileTask(session)
    session.record("model.json", {"model": codex_bedrock_runtime_model})
    command = [
        str(session.binary),
        "configure",
        "--workspace",
        workspace,
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
    ]
    with ConfigureTerminal(session, "codex", command, "configure-bedrock-provider") as configure:
        configure.select_agent("Codex")
        configure.choose("How should Codex get its models?", "External Models")
        configure.choose("Select a model provider service:", codex_bedrock_runtime_provider)
        configure.finish(timeout=240)
    assert session.workspace_state()["provider_services"]["codex"] == codex_bedrock_runtime_provider
    assert codex_bedrock_runtime_provider in session.run("status").stdout

    command = [str(session.binary), "codex", "--", "--model", codex_bedrock_runtime_model]
    with AgentTerminal(session, "codex", command, "bedrock-provider-session") as tui:
        tui.boot()
        tui.submit(task.prompt)
        tui.wait_for_task(task, timeout=300)
        tui.exit_normally()
    task.assert_completed(session, "codex")
    assert_completed_task_model(session, "codex", task.value, codex_bedrock_runtime_model)
    session.assert_not_routed()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.usefixtures("unmanaged_workspace")
def test_ug_configure_codex_bedrock_mantle_mps(
    live_session, workspace, codex_bedrock_mantle_provider, codex_bedrock_mantle_model
):
    """Scenario: select the Bedrock Mantle MPS in ug configure, then launch Codex on GPT-5.6.

    Expected: ug saves the provider, and an interactive launch without --provider completes
    a file-reading task on the selected Mantle model, exits normally, and leaves routing off.
    """
    session = live_session
    task = FileTask(session)
    session.record("model.json", {"model": codex_bedrock_mantle_model})
    command = [
        str(session.binary),
        "configure",
        "--workspace",
        workspace,
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
    ]
    with ConfigureTerminal(session, "codex", command, "configure-mantle-provider") as configure:
        configure.select_agent("Codex")
        configure.choose("How should Codex get its models?", "External Models")
        configure.choose("Select a model provider service:", codex_bedrock_mantle_provider)
        configure.finish(timeout=240)
    assert session.workspace_state()["provider_services"]["codex"] == codex_bedrock_mantle_provider
    assert codex_bedrock_mantle_provider in session.run("status").stdout

    command = [str(session.binary), "codex", "--", "--model", codex_bedrock_mantle_model]
    with AgentTerminal(session, "codex", command, "mantle-provider-session") as tui:
        tui.boot()
        tui.submit(task.prompt)
        tui.wait_for_task(task, timeout=300)
        tui.exit_normally()
    task.assert_completed(session, "codex")
    assert_completed_task_model(session, "codex", task.value, codex_bedrock_mantle_model)
    session.assert_not_routed()
