"""Live budget recommendation and default-model checks for a fixed workspace tier.

Above-tier spend comes from the cuj5-spend-seed workflow; if those cases fail with zero spend,
don't change the assertions: see "If the above-tier CUJ5 cases fail" in tests/integration/README.md.
"""

import json
import re
from decimal import ROUND_HALF_UP, Decimal

import pytest

from scripts import seed_cuj5_spend
from tests.integration.utils.terminal import AgentTerminal, TerminalProcess
from tests.owners import TestOwner

from .base import BaseCujTest
from .helpers.constants import CLAUDE, CODEX, MANAGED_PATHS, CodingAgent
from .helpers.workspace import Workspace

CUJ_NAME = "CUJ 5 · Budget-driven defaults"


class _BudgetDefaultsBase(BaseCujTest):
    WORKSPACE_URL = seed_cuj5_spend.HOST
    BUDGET_ID = seed_cuj5_spend.BUDGET_ID
    SONNET_MODEL = seed_cuj5_spend.SONNET_MODEL
    SOL_MODEL = "system.ai.gpt-5-6-sol"
    LUNA_MODEL = seed_cuj5_spend.LUNA_MODEL


class TestCujBudgetDefaultsBelowTier(_BudgetDefaultsBase):
    CLIENT_ID_ENV = "UG_BUDGET_CUJ_SP_CLIENT_ID"
    CLIENT_SECRET_ENV = "UG_BUDGET_CUJ_SP_CLIENT_SECRET"

    @pytest.mark.owner(test_owner=TestOwner.ANDY_XU_DB)
    def test_bare_ug_uses_claude_default_below_budget_tier(self, cuj):
        """Scenario: launch bare ``ug`` as a fresh principal below the fixed 1% tier.

        Expected: the published config keeps Claude/Sonnet as the default, the real recommendation
        also selects Claude/Sonnet, and the real Claude TUI starts on that model without a prompt,
        inference request, budget write, or account-login flow. A fresh principal may have no
        spend counters yet; when the backend returns an effective threshold, omitted spend is
        treated as zero and must remain below the 1% tier. If both figures are absent, this case
        verifies default selection without a numeric spend assertion.
        """
        session, workspace, _ = cuj
        config_path = "/api/ai-gateway/v2/coding-agent-configs"
        config = workspace.config()
        assert config["default_agent"] == CodingAgent.CLAUDE_CODE, config
        claude = Workspace.agent_configs(config)[CodingAgent.CLAUDE_CODE]
        claude_defaults = claude["default_models"]
        assert claude_defaults["default_model"] == self.SONNET_MODEL, config
        assert config["smart_defaults"]["budget_id"] == self.BUDGET_ID, config
        assert config["smart_defaults"]["tiers"] == [
            {
                "spending_percentage": 0.01,
                "recommended_agent": CodingAgent.CODEX,
                "recommended_model": self.LUNA_MODEL,
            }
        ], config

        session.configure(
            [
                "configure",
                "--workspace",
                self.WORKSPACE_URL,
                "--skip-upgrade",
                "--disable-databricks-ai-tools",
            ]
        )

        recommendation = workspace.client.api_client.do(
            "POST", path=config_path + ":recommendModel", body={}
        )
        assert recommendation.get("recommended_agent") == CodingAgent.CLAUDE_CODE, recommendation
        assert recommendation.get("recommended_model") == self.SONNET_MODEL, recommendation

        threshold = recommendation.get("effective_threshold")
        spend = recommendation.get("current_spend")
        if threshold is not None:
            threshold = Decimal(str(threshold))
            assert threshold > 0, recommendation
            spend = Decimal("0") if spend is None else Decimal(str(spend))
            assert spend >= 0, recommendation
            assert spend / threshold < Decimal("0.01"), recommendation
        else:
            # A fresh principal can have no usage counter; that does not establish a numeric ratio.
            assert spend is None, recommendation

        with AgentTerminal(session, CLAUDE, [str(session.binary)], "budget-default-claude") as tui:
            tui.boot(timeout=240)
            claude_settings = session.home / ".claude" / "ucode-settings.json"
            settings = json.loads(claude_settings.read_text())
            assert settings["env"]["ANTHROPIC_MODEL"] == self.SONNET_MODEL, settings
            tui.wait_for(
                lambda text: re.search(r"Claude Sonnet 4\.6\s*·", text),
                "Claude's native Sonnet model header",
            )
            tui.exit_normally()


class TestCujBudgetDefaults(_BudgetDefaultsBase):
    def _monthly_personal_spend_status(self, workspace):
        """Read the fixed budget's monthly per-user limit; the SDK has no typed endpoint."""
        seen, token = set(), None
        matches = []
        for _ in range(100):
            params = {"page_size": "100"}
            if token:
                params["page_token"] = token
            result = workspace.client.api_client.do(
                "GET", "/api/ai-gateway/v2/budget-spend-statuses", query=params
            )
            for budget in result.get("budget_spend_statuses", []):
                if budget["name"].rsplit("/", 1)[-1] == self.BUDGET_ID:
                    matches.extend(
                        status
                        for status in budget["alert_spend_statuses"]
                        if status["scope_type"] == "ALERT_CONFIGURATION_SCOPE_TYPE_PER_USER"
                        and status["time_period"] == "MONTH"
                    )
            token = result.get("next_page_token")
            if not token:
                break
            assert token not in seen, "Budget pagination repeated a token"
            seen.add(token)
        else:
            raise AssertionError("Budget pagination exceeded 100 pages")
        assert len(matches) == 1, f"Expected one monthly personal limit: {matches}"
        return matches[0]

    @pytest.mark.owner(test_owner=TestOwner.ANDY_XU_DB)
    def test_bare_ug_shows_luna_recommendation_and_starts_codex(self, cuj):
        """Scenario: launch bare ``ug`` with the fixed 1% Luna budget tier active.

        Expected: read-only `usage --all` reports the fixed budget's monthly personal spend,
        threshold, and percentage within live readings before and after the command. The real
        backend recommends Codex/Luna, the launch panel displays that recommendation, and the
        native Codex TUI starts and exits normally, without budget writes or an inference task.
        Applying the recommended Luna model over the managed Sol default is outside this coverage.
        """
        session, workspace, _ = cuj
        config_path = "/api/ai-gateway/v2/coding-agent-configs"
        config = workspace.config()
        assert config["default_agent"] == CodingAgent.CLAUDE_CODE, config
        codex_agent = Workspace.agent_configs(config)[CodingAgent.CODEX]
        live_default_model = codex_agent.get("default_models", {}).get("default_model")
        assert live_default_model == self.SOL_MODEL, (
            f"Live Codex config model mismatch: expected {self.SOL_MODEL!r}, "
            f"got {live_default_model!r}"
        )
        assert config["smart_defaults"]["budget_id"] == self.BUDGET_ID, config
        assert config["smart_defaults"]["tiers"] == [
            {
                "spending_percentage": 0.01,
                "recommended_agent": CodingAgent.CODEX,
                "recommended_model": self.LUNA_MODEL,
            }
        ], config

        session.configure(
            [
                "configure",
                "--workspace",
                self.WORKSPACE_URL,
                "--skip-upgrade",
                "--disable-databricks-ai-tools",
            ]
        )

        before_usage = self._monthly_personal_spend_status(workspace)
        # Use the full list so other budgets cannot displace the fixed budget from the top five.
        usage = session.run("usage", "--all", timeout=120)
        after_usage = self._monthly_personal_spend_status(workspace)
        recommendation = workspace.client.api_client.do(
            "POST", path=config_path + ":recommendModel", body={}
        )
        assert recommendation.get("recommended_agent") == CodingAgent.CODEX, recommendation
        assert recommendation.get("recommended_model") == self.LUNA_MODEL, recommendation

        output = session.redact(usage.stdout + usage.stderr, strip_ansi=True)
        assert "Your Unity Gateway spend limits" in output, output
        match = re.search(
            rf"([\d.]+)% used\s+Monthly personal limit \(budget {self.BUDGET_ID[:8]}\)"
            r"\s+\$([\d,]+\.\d{2}) of \$([\d,]+\.\d{2}) used",
            output,
        )
        assert match, output
        displayed_percent, displayed_spend, displayed_threshold = match.groups()
        displayed_spend = Decimal(displayed_spend.replace(",", ""))
        displayed_threshold = Decimal(displayed_threshold.replace(",", ""))
        cent = Decimal("0.01")

        before_spend = Decimal(str(before_usage["spend"]))
        after_spend = Decimal(str(after_usage["spend"]))
        before_threshold = Decimal(str(before_usage["threshold"]))
        after_threshold = Decimal(str(after_usage["threshold"]))
        assert before_spend <= after_spend, (before_usage, after_usage)
        assert before_threshold == after_threshold, (before_usage, after_usage)
        assert displayed_threshold == before_threshold.quantize(cent, rounding=ROUND_HALF_UP)
        assert (
            before_spend.quantize(cent, rounding=ROUND_HALF_UP)
            <= displayed_spend
            <= after_spend.quantize(cent, rounding=ROUND_HALF_UP)
        ), (before_usage, after_usage, displayed_spend)
        assert (
            Decimal(str(before_usage["percent_consumed"]))
            <= Decimal(displayed_percent)
            <= Decimal(str(after_usage["percent_consumed"]))
        ), (before_usage, after_usage, usage)

        with AgentTerminal(session, CODEX, [str(session.binary)], "budget-luna") as tui:
            tui.boot(timeout=240)
            transcript = session.redact(
                "".join(tui.output) + "\n" + tui.visible,
                strip_ansi=True,
            )
            assert re.search(
                rf"Recommended agent is Codex with model {re.escape(self.LUNA_MODEL)}\.",
                transcript,
            ), (
                "Codex launch did not display the backend recommendation "
                f"for {self.LUNA_MODEL!r}:\n{transcript}"
            )
            tui.exit_normally()


class TestCujBudgetDefaultsExplicitClaude(_BudgetDefaultsBase):
    @pytest.mark.owner(test_owner=TestOwner.ANDY_XU_DB)
    def test_ug_claude_starts_on_sonnet_despite_codex_luna_recommendation(self, cuj):
        """Scenario: launch explicit ``ug claude`` for an above-tier principal.

        Expected: the live backend recommends Codex/Luna, and the Claude launch displays
        that recommendation while its generated model setting and native header select Sonnet.
        No task is submitted; this checks startup selection, not the model used for inference.
        """
        session, workspace, _ = cuj
        session.configure(
            [
                "configure",
                "--workspace",
                self.WORKSPACE_URL,
                "--skip-upgrade",
                "--disable-databricks-ai-tools",
            ]
        )
        recommendation = workspace.client.api_client.do(
            "POST", path="/api/ai-gateway/v2/coding-agent-configs:recommendModel", body={}
        )
        assert recommendation.get("recommended_agent") == CodingAgent.CODEX, recommendation
        assert recommendation.get("recommended_model") == self.LUNA_MODEL, recommendation

        with AgentTerminal(
            session, CLAUDE, [str(session.binary), CLAUDE], "explicit-claude"
        ) as tui:
            tui.boot(timeout=240)
            transcript = session.redact(
                "".join(tui.output) + "\n" + tui.visible,
                strip_ansi=True,
            )
            assert re.search(
                rf"Recommended agent is Codex with model {re.escape(self.LUNA_MODEL)}\.",
                transcript,
            ), (
                "Claude launch did not display the backend recommendation "
                f"for {self.LUNA_MODEL!r}:\n{transcript}"
            )
            claude_settings = session.home / ".claude" / "ucode-settings.json"
            settings = json.loads(claude_settings.read_text())
            assert settings["env"]["ANTHROPIC_MODEL"] == self.SONNET_MODEL, settings
            tui.wait_for(
                lambda text: re.search(r"Claude Sonnet 4\.6\s*·", text),
                "Claude's native Sonnet model header",
            )
            tui.exit_normally()


class TestCujBudgetDefaultsExplicitClaudeModel(_BudgetDefaultsBase):
    @pytest.mark.owner(test_owner=TestOwner.BILLIAM_WANG)
    def test_ug_claude_model_flag_keeps_settings_under_budget_tier(self, cuj):
        """Scenario: above the tier, launch ``ug claude --model <Sonnet id>``, then plain
        ``ug claude``.

        Expected: the backend still recommends Codex/Luna and the launch displays it, and Claude's
        native header selects Sonnet. Neither launch changes the user settings file or the
        OS-managed settings file: both stay byte-identical to what ``ug configure`` wrote, with
        Sonnet as ``ANTHROPIC_MODEL``. Configure runs in a terminal so it writes the OS-managed
        file. The workspace publishes Sonnet as its only Claude model, so
        the explicit model equals the admin default; this checks that an explicit ``--model``
        writes no file, not that it switches models. No task is submitted.
        """
        session, workspace, _ = cuj
        config = workspace.config()
        claude = Workspace.agent_configs(config)[CodingAgent.CLAUDE_CODE]
        assert claude["default_models"]["default_model"] == self.SONNET_MODEL, config
        assert claude["models"]["model_services"] == [self.SONNET_MODEL], config

        # Unlike `session.configure`, a terminal lets configure write the OS-managed file through
        # the runner's passwordless sudo, as an interactive user's configure does.
        with TerminalProcess(
            session,
            "ug",
            [
                str(session.binary),
                "configure",
                "--workspace",
                self.WORKSPACE_URL,
                "--skip-upgrade",
                "--disable-databricks-ai-tools",
            ],
            "configure-with-managed-settings",
        ) as terminal:
            terminal.finish(timeout=240)
        recommendation = workspace.client.api_client.do(
            "POST", path="/api/ai-gateway/v2/coding-agent-configs:recommendModel", body={}
        )
        assert recommendation.get("recommended_agent") == CodingAgent.CODEX, recommendation
        assert recommendation.get("recommended_model") == self.LUNA_MODEL, recommendation

        user_settings = session.home / ".claude" / "ucode-settings.json"
        managed_settings = MANAGED_PATHS[0]
        assert managed_settings.is_file(), "configure in a terminal wrote no managed settings"
        configured = {path: path.read_bytes() for path in (user_settings, managed_settings)}
        for path, content in configured.items():
            assert json.loads(content)["env"]["ANTHROPIC_MODEL"] == self.SONNET_MODEL, path

        with AgentTerminal(
            session,
            CLAUDE,
            [str(session.binary), CLAUDE, "--model", self.SONNET_MODEL],
            "explicit-claude-model",
        ) as tui:
            tui.boot(timeout=240)
            transcript = session.redact(
                "".join(tui.output) + "\n" + tui.visible,
                strip_ansi=True,
            )
            assert re.search(
                rf"Recommended agent is Codex with model {re.escape(self.LUNA_MODEL)}\.",
                transcript,
            ), (
                "Claude launch did not display the backend recommendation "
                f"for {self.LUNA_MODEL!r}:\n{transcript}"
            )
            tui.wait_for(
                lambda text: re.search(r"Claude Sonnet 4\.6\s*·", text),
                "Claude's native Sonnet model header",
            )
            tui.exit_normally()
        for path, content in configured.items():
            assert path.read_bytes() == content, f"`--model` launch rewrote {path}"

        with AgentTerminal(
            session, CLAUDE, [str(session.binary), CLAUDE], "plain-claude-after-model"
        ) as tui:
            tui.boot(timeout=240)
            tui.wait_for(
                lambda text: re.search(r"Claude Sonnet 4\.6\s*·", text),
                "Claude's native Sonnet model header",
            )
            tui.exit_normally()
        for path, content in configured.items():
            assert path.read_bytes() == content, f"plain launch rewrote {path}"
