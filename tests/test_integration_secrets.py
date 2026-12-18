"""Keep reusable integration workflow secret boundaries explicit."""

import re

from tests.test_integration_contract import _jobs, _workflow

INTEGRATION_SECRETS = {
    "UCODE_TEST_WORKSPACE",
    "DATABRICKS_BEARER",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CODEX_OAUTH_TOKEN",
    "COPILOT_SEAT_GITHUB_TOKEN",
    "COPILOT_APP_LOGIN",
    "UG_ANTHROPIC_MPS_CLIENT_SECRET",
    "E2E_ADMIN_WORKSPACE",
    "E2E_ADMIN_SP_CLIENT_ID",
    "E2E_ADMIN_SP_CLIENT_SECRET",
    "UG_CUJ_SP_CLIENT_ID",
    "UG_CUJ_SP_CLIENT_SECRET",
    "UG_BUDGET_CUJ_SP_CLIENT_ID",
    "UG_BUDGET_CUJ_SP_CLIENT_SECRET",
    "MDM_E2E_PROVISION_CLIENT_ID",
    "MDM_E2E_PROVISION_CLIENT_SECRET",
    "MDM_E2E_CALLER_CLIENT_ID",
    "MDM_E2E_CALLER_CLIENT_SECRET",
}
COWORK_SECRETS = {
    "UCODE_TEST_WORKSPACE",
    "DATABRICKS_BEARER",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "UG_ANTHROPIC_MPS_CLIENT_SECRET",
}


def _declared_secrets(workflow):
    call = _workflow(workflow).split("  workflow_call:\n", 1)[1].split("    inputs:\n", 1)[0]
    return set(re.findall(r"(?m)^      ([A-Z][A-Z0-9_]+):$", call))


def _referenced_secrets(text):
    return set(re.findall(r"\bsecrets\.([A-Z][A-Z0-9_]+)\b", text))


def _passed_secrets(job):
    assert "    secrets: inherit" not in job
    block = job.split("    secrets:\n", 1)[1]
    passed = dict(
        re.findall(r"(?m)^      ([A-Z][A-Z0-9_]+): \$\{\{ secrets\.([A-Z][A-Z0-9_]+) }}$", block)
    )
    assert set(passed) == set(re.findall(r"(?m)^      ([A-Z][A-Z0-9_]+):", block))
    return passed


def test_integration_declares_only_its_used_secrets():
    assert _declared_secrets("integration.yml") == INTEGRATION_SECRETS
    assert _referenced_secrets(_workflow("integration.yml")) == INTEGRATION_SECRETS


def test_cowork_receives_only_its_used_secrets():
    assert _declared_secrets("cowork.yml") == COWORK_SECRETS
    assert _referenced_secrets(_workflow("cowork.yml")) == COWORK_SECRETS
    assert _passed_secrets(_jobs("integration.yml")["cowork"]) == {
        name: name for name in COWORK_SECRETS
    }


def test_fork_integration_passes_only_integration_secrets():
    assert _passed_secrets(_jobs("fork-integration.yml")["integration"]) == {
        name: name for name in INTEGRATION_SECRETS
    }
