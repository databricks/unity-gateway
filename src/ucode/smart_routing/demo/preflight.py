"""Model checks against one authenticated workspace, with an injectable gateway boundary."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ucode.smart_routing.demo.capabilities import CODEX_DEMO_UNSUPPORTED
from ucode.smart_routing.demo.configuration import (
    SourceConfiguration,
    effective_claude_settings,
    on_routing_readiness,
    source_configuration,
)
from ucode.smart_routing.demo.content import Manifest, executable
from ucode.smart_routing.demo.credentials import AUTH_CACHE_NOTICE, noninteractive_token
from ucode.smart_routing.pricing import ModelPrice, model_key


@dataclass
class HarnessInventory:
    version: str
    ready: bool
    workspace: str
    main_model: str | None
    defaults: list[str]
    route_models: list[str]
    listed_models: list[str]
    reason: str = ""


class Gateway(Protocol):
    def system_models(self) -> list[str]: ...
    def source(self, harness: str, model: str | None = None) -> SourceConfiguration: ...
    def tagging_supported(self, harness: str) -> bool: ...
    def routing_ready(self, harness: str) -> tuple[bool, str]: ...
    def hosted(self, model: str) -> tuple[bool | None, str]: ...
    def inventory(self, harness: str, model: str | None) -> HarnessInventory: ...
    def prices(self, models: list[str]) -> dict[str, ModelPrice]: ...
    def probe(self, harness: str, model: str) -> str | None: ...
    def validate(self, harness: str, models: list[str]) -> tuple[dict, str | None]: ...


@dataclass
class PreflightResult:
    checks: list[dict] = field(default_factory=list)
    prices: dict[str, ModelPrice] = field(default_factory=dict)
    main_models: dict[str, str | None] = field(default_factory=dict)
    skipped_models: list[str] = field(default_factory=list)
    recipe_inventory: dict[str, dict] = field(default_factory=dict)
    recipe_tables: dict[str, dict] = field(default_factory=dict)
    configuration_changes: list[str] = field(default_factory=list)
    request_tagging: dict[str, bool] = field(default_factory=dict)
    probe_plan: dict[str, list[str]] = field(default_factory=dict)
    probes_executed: dict[str, list[str]] = field(default_factory=dict)
    workspace: dict = field(default_factory=dict)
    pools: dict[str, list[str]] = field(default_factory=dict)
    skipped_harnesses: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return bool(self.workspace and not self.workspace.get("signed_in")) or any(
            not row["ok"] and row["blocking"] for row in self.checks
        )

    def document(self) -> dict:
        return {
            "checks": self.checks,
            "workspace": self.workspace,
            "skipped_harnesses": self.skipped_harnesses,
            "blocked": self.blocked,
            "pools": self.pools,
            "main_models": self.main_models,
            "skipped_models": self.skipped_models,
            "recipe_inventory": self.recipe_inventory,
            "recipe_tables": self.recipe_tables,
            "configuration_changes": self.configuration_changes,
            "request_tagging": self.request_tagging,
            "probe_plan": self.probe_plan,
            "probes_executed": self.probes_executed,
            "billable_probes_planned": sum(map(len, self.probe_plan.values())),
            "notes": [
                AUTH_CACHE_NOTICE,
                "Callable checks make tiny billable requests; their cost is separate from the comparison.",
                "The router validates only the options supplied for this run.",
                "Only the final validated worker pool is offered to the router."
                if self.pools
                else "--skip-missing waives optional checks without changing native discovery.",
            ],
        }


def preflight(
    manifest: Manifest | None,
    client: Gateway,
    *,
    harnesses: tuple[str, ...] = ("claude", "codex"),
    model: str | None = None,
    skip_missing: bool = False,
    announce: Callable[[str], None] | None = None,
    yes: bool = False,
    confirm_probes: Callable[[int], bool] | None = None,
    max_unconfirmed_probes: int = 25,
    show_progress: bool = False,
) -> PreflightResult:
    result = PreflightResult(workspace=dict(getattr(client, "workspace_info", {})))
    notify = announce or (lambda text: print(text, file=sys.stderr))
    notify(AUTH_CACHE_NOTICE)

    def check(
        harness: str, name: str, ok: bool | None, detail: str, hint: str, *, blocking: bool = True
    ) -> None:
        result.checks.append(
            {
                "harness": harness,
                "check": name,
                "ok": ok,
                "detail": detail,
                "hint": "" if ok else hint,
                "blocking": blocking,
            }
        )

    if manifest is not None:
        check(
            "both",
            "demo repository",
            True,
            manifest.name,
            "Use a published ug release and check GitHub connectivity.",
        )
    if manifest is not None and manifest.controlled_delegation:
        for harness in harnesses:
            main = model or manifest.main_models[harness]
            if not main.startswith("system.ai."):
                raise ValueError("Use a system.ai model for the comparison.")
            result.main_models[harness] = main
            source = client.source(harness, main)
            check(
                harness,
                "Models source",
                source.databricks_hosted,
                source.description,
                source.command,
            )
            if not source.databricks_hosted:
                continue
            inv = client.inventory(harness, main)
            check(
                harness,
                "harness",
                inv.ready,
                inv.version,
                "Configure or update " + harness + " first.",
            )
            check(
                harness,
                "workspace/auth",
                bool(inv.workspace),
                inv.workspace,
                "Sign in to the configured workspace.",
            )
            if not inv.ready or not inv.workspace:
                continue
            result.request_tagging[harness] = (
                client.tagging_supported(harness) and harness == "claude"
            )
            pool = recipe_pool(client, harness)
            result.pools[harness] = pool
            check(
                harness,
                "route options",
                bool(pool),
                f"{len(pool)} eligible",
                "Check the active Smart Routing recipe.",
            )
            if main not in pool:
                raise ValueError(
                    f"{main} is not in this workspace's recipe. Choose --model from "
                    + ", ".join(pool)
                )
            rates = client.prices(pool)
            result.prices.update({model_key(k): v for k, v in rates.items()})
            for m in pool:
                rate = result.prices.get(model_key(m), ModelPrice())
                priced = rate.input is not None and rate.output is not None
                check(
                    harness,
                    f"priced: {m}",
                    priced,
                    "USD rates available" if priced else "Missing USD rates",
                    "Check Gateway endpoint rates.",
                )
            result.probe_plan[harness] = list(pool)
        if result.blocked:
            return result
        from concurrent.futures import ThreadPoolExecutor

        def probe_one(pair: tuple[str, str]) -> str | None:
            try:
                return client.probe(*pair)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                return str(exc)

        plan = [(h, m) for h, models in result.probe_plan.items() for m in models]
        notify(f"Checking access to {len(plan)} models with one small paid request each…")
        if (
            len(plan) > max_unconfirmed_probes
            and not yes
            and (not confirm_probes or not confirm_probes(len(plan)))
        ):
            raise ValueError(f"Confirm {len(plan)} model probes before starting the demo.")
        from contextlib import nullcontext
        from time import monotonic

        from ucode.ui import spinner

        start = monotonic()

        def progress():
            done = sum(map(len, result.probes_executed.values()))
            return f" Checking model access  {done}/{len(plan)}  ·  {monotonic() - start:.0f}s"

        with (
            spinner(progress) if show_progress else nullcontext(),
            ThreadPoolExecutor(max_workers=3) as executor,
        ):
            for (h, m), error in zip(plan, executor.map(probe_one, plan), strict=True):
                result.probes_executed.setdefault(h, []).append(m)
                # An endpoint can advertise a service across agents while explicitly
                # rejecting one wire API. Access failures and timeouts still block.
                unsupported = bool(
                    error
                    and error.startswith("HTTP 400")
                    and "api is not enabled for model" in error.lower()
                )
                if error and m != result.main_models[h] and (unsupported or skip_missing):
                    result.skipped_models.append(
                        f"{h}: {m} ({'API unavailable' if unsupported else error})"
                    )
                    result.pools[h].remove(m)
                    continue
                check(
                    h,
                    f"callable: {m}",
                    error is None,
                    error or "Invocation passed",
                    "Check EXECUTE access and model availability.",
                )
        for h in harnesses:
            # Validate the exact final pool as a whole, including tier requirements.
            pool = result.pools[h]
            payload, error = client.validate(h, pool) if pool else ({}, "No callable models.")
            result.recipe_inventory[h] = payload
            ok = (
                not error
                and payload.get("is_supported") is True
                and eligible_model_keys(payload, h) == {model_key(m) for m in pool}
            )
            check(
                h,
                "routes:validate",
                ok,
                error
                or str(
                    payload.get(
                        "metadata", "Recipe accepted" if ok else "Recipe inventory changed."
                    )
                ),
                "Check recipe eligibility and model access.",
            )
            result.recipe_tables[h] = recipe_table(
                result.recipe_inventory[h], h, result.pools[h], [], {}
            )
        return result
    inventories = {}
    for harness in harnesses:
        if manifest is not None and harness == "codex":
            check(
                harness,
                "demo support",
                False,
                CODEX_DEMO_UNSUPPORTED,
                "Use the Claude demo; doctor --codex remains available.",
                blocking=len(harnesses) == 1,
            )
            if len(harnesses) == 1:
                notify("Planned billable model probes: 0 (unsupported demo harness).")
                return result
        try:
            source = client.source(harness, model)
            check(
                harness,
                "Models source",
                source.databricks_hosted,
                source.description
                + ("" if source.databricks_hosted else " — not Databricks-hosted"),
                f"Run: {source.command}",
            )
            if not source.databricks_hosted:
                continue
            if harness == "claude":
                permitted, policy = client.routing_ready(harness)
                check(
                    harness,
                    "ON routing/hook policy",
                    permitted,
                    policy,
                    "Ask the administrator to allow UG routing hooks and enabled routing flags.",
                )
                if not permitted:
                    continue
            result.request_tagging[harness] = client.tagging_supported(harness)
            inventory = client.inventory(harness, model)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            check(
                harness,
                "readiness/auth",
                False,
                str(exc),
                "Run `ug claude` once to sign in, then retry.",
            )
            result.skipped_harnesses.append(harness)
            continue
        inventories[harness] = inventory
        result.main_models[harness] = inventory.main_model
        check(
            harness,
            "harness",
            inventory.ready,
            inventory.version + (f" — {inventory.reason}" if inventory.reason else ""),
            f"Install/update {harness} and configure it for the installed workspace.",
        )
        check(
            harness,
            "workspace/auth",
            bool(inventory.workspace),
            inventory.workspace or "No configured workspace.",
            "Configure ug for a workspace, then authenticate that profile.",
        )

    # Discover eligibility before planning any paid probes. A successful opaque verdict
    # does not establish which optional candidates are eligible.
    required_by_harness = {}
    eligible_by_harness = {}
    unions = {}
    for harness, inventory in inventories.items():
        if not inventory.ready or not inventory.workspace:
            continue
        required = list(
            dict.fromkeys(
                [*inventory.defaults, *([inventory.main_model] if inventory.main_model else [])]
            )
        )
        required_by_harness[harness] = required
        if not inventory.main_model:
            check(
                harness,
                "main model",
                False,
                "Could not resolve the native default.",
                "Set a native default, or pass --model to demo/preflight.",
            )
        if harness == "claude" and not inventory.defaults:
            check(
                harness,
                "family defaults",
                False,
                "No Claude family default models could be resolved.",
                "Refresh the existing ug Claude configuration before running the demo.",
            )
        expected = manifest.expected_route_models[harness] if manifest is not None else []
        union = list(dict.fromkeys(inventory.route_models))
        unions[harness] = union
        check(
            harness,
            "route options",
            bool(inventory.route_models),
            f"{len(inventory.route_models)} discovered",
            "Refresh the configured model catalog.",
        )
        try:
            payload, reason = client.validate(harness, union)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            payload, reason = {}, str(exc)
        result.recipe_inventory[harness] = payload
        accepted = reason is None and payload.get("is_supported") is True
        check(
            harness,
            "routes:validate",
            accepted,
            reason
            or (
                "session options accepted; native launch revalidates its own options"
                if accepted
                else str(payload.get("metadata", "rejected"))
            ),
            "Ask the workspace admin to enable the recipe and its required model tiers.",
        )
        eligible_by_harness[harness] = (
            eligible_model_keys(payload, harness)
            if isinstance(payload.get("eligible_route_options"), list)
            else None
        )
        offered = {model_key(value) for value in inventory.route_models}
        for value in expected:
            present = model_key(value) in offered
            check(
                harness,
                f"expected: {value}",
                present,
                "present" if present else "missing from launch route options",
                "Ask the admin to expose the expected model, or use --skip-missing.",
                blocking=not skip_missing,
            )
            if not present and skip_missing:
                result.skipped_models.append(f"{harness}: {value}")

    all_models = list(
        dict.fromkeys(
            value
            for harness in unions
            for value in [*required_by_harness[harness], *unions[harness]]
        )
    )
    if all_models:
        try:
            result.prices = {
                model_key(key): value for key, value in client.prices(all_models).items()
            }
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            check(
                "both",
                "gateway prices",
                False,
                str(exc),
                "Ask the workspace admin to expose USD endpoint rates.",
            )
    model_checks: dict[str, dict] = {}
    scheduled = []
    for harness, union in unions.items():
        inventory = inventories[harness]
        required_keys = {model_key(value) for value in required_by_harness[harness]}
        offered = {model_key(value) for value in inventory.route_models}
        listed = {model_key(value) for value in inventory.listed_models}
        eligible = eligible_by_harness[harness]
        candidates = {}
        for value in [*required_by_harness[harness], *union]:
            candidates.setdefault(model_key(value), value)
        checks = model_checks.setdefault(harness, {})
        for key, candidate in candidates.items():
            mandatory = key in required_keys
            offered_eligible = key in offered and eligible is not None and key in eligible
            blocking = mandatory or (
                key in offered and (eligible is None or key in eligible) and not skip_missing
            )
            try:
                hosted, host_reason = client.hosted(candidate)
            except (OSError, RuntimeError, ValueError) as exc:
                hosted, host_reason = None, str(exc)
            present = key in listed
            price = result.prices.get(key, ModelPrice())
            priced = price.input is not None and price.output is not None
            check(
                harness,
                f"hosting: {candidate}",
                hosted is True,
                host_reason,
                "Check model-service destinations and permissions.",
                blocking=blocking,
            )
            check(
                harness,
                f"listed: {candidate}",
                present,
                "listed" if present else "not listed",
                "Ask the admin to expose this model.",
                blocking=blocking,
            )
            check(
                harness,
                f"priced: {candidate}",
                priced,
                "USD input/output rates available" if priced else "USD rates unavailable",
                "Ask the admin to configure USD endpoint rates.",
                blocking=blocking,
            )
            checks[key] = {"priced": priced, "callable": None}
            if present and priced and hosted is True and (mandatory or offered_eligible):
                result.probe_plan.setdefault(harness, []).append(candidate)
                scheduled.append((harness, candidate, key, mandatory, blocking))
            else:
                detail = (
                    "Not probed: not required or offered-and-eligible."
                    if not mandatory and not offered_eligible
                    else "Probe not sent: model not listed, hosted or priced."
                )
                check(
                    harness,
                    f"callable: {candidate}",
                    None,
                    detail,
                    "Use --skip-missing to waive unknown callability, or resolve the missing probe prerequisites.",
                    blocking=(mandatory or key in offered) and not skip_missing,
                )
                if skip_missing and (mandatory or key in offered):
                    result.skipped_models.append(f"{harness}: {candidate}")
                if (
                    blocking
                    and not mandatory
                    and skip_missing
                    and (not present or not priced or hosted is not True)
                ):
                    result.skipped_models.append(f"{harness}: {candidate}")
                elif (
                    not mandatory
                    and key in offered
                    and (not present or not priced or hosted is not True)
                    and skip_missing
                ):
                    result.skipped_models.append(f"{harness}: {candidate}")
    if not unions and result.skipped_harnesses:
        notify("Model checks SKIPPED: workspace sign-in or harness readiness is required.")
        return result
    count = sum(map(len, result.probe_plan.values()))
    details = ", ".join(f"{harness} {len(models)}" for harness, models in result.probe_plan.items())
    notify(
        f"Planned billable model probes: {count}"
        + (f" ({details}); output caps: Claude 1, Codex 16 tokens." if details else ".")
    )
    approved = count <= max_unconfirmed_probes or yes
    if not approved and confirm_probes is not None:
        approved = confirm_probes(count)
    if not approved:
        check(
            "both",
            "billable probe confirmation",
            False,
            f"{count} billable probes exceed the unconfirmed limit of {max_unconfirmed_probes}; no probes were sent.",
            "Rerun interactively and confirm the count, or pass --yes.",
        )
    for harness, candidate, key, mandatory, blocking in scheduled:
        if not approved:
            check(
                harness,
                f"callable: {candidate}",
                None,
                "UNKNOWN: billable probe confirmation was not granted.",
                "Confirm the planned probes or pass --yes.",
                blocking=True,
            )
            continue
        result.probes_executed.setdefault(harness, []).append(candidate)
        try:
            reason = client.probe(harness, candidate)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            reason = str(exc)
        model_checks[harness][key]["callable"] = reason is None
        check(
            harness,
            f"callable: {candidate}",
            reason is None,
            reason or "tiny inference probe passed",
            "Check InvokeModelService permission and model availability.",
            blocking=blocking,
        )
        if reason and not mandatory and skip_missing:
            result.skipped_models.append(f"{harness}: {candidate}")
    for harness in unions:
        inventory = inventories[harness]
        result.recipe_tables[harness] = recipe_table(
            result.recipe_inventory[harness],
            harness,
            inventory.route_models,
            manifest.expected_route_models[harness] if manifest is not None else [],
            model_checks[harness],
            inventory.listed_models,
        )
    result.skipped_models = sorted(set(result.skipped_models))
    return result


def recipe_pool(client: Gateway, harness: str) -> list[str]:
    """Ask the router which hosted services are in the recipe, independently of the installed picker."""
    models = list(dict.fromkeys(m for m in client.system_models() if m.startswith("system.ai.")))
    pool = []
    for start in range(0, len(models), 50):
        batch = models[start : start + 50]
        payload, error = client.validate(harness, batch)
        if error or not isinstance(payload.get("eligible_route_options"), list):
            raise RuntimeError(error or "The gateway did not return eligible recipe options.")
        eligible = eligible_model_keys(payload, harness)
        pool.extend(m for m in batch if model_key(m) in eligible)
    if not pool:
        raise RuntimeError("No system.ai models in this workspace are eligible for Smart Routing.")
    return pool


def eligible_model_keys(payload: dict, harness: str) -> set[str]:
    from ucode.constants import ROUTER_HARNESS_CLAUDE_CODE
    from ucode.smart_routing.route_validation import _route_options

    aliases = {harness, ROUTER_HARNESS_CLAUDE_CODE} if harness == "claude" else {harness}
    return {
        model_key(option["model"])
        for option in _route_options(payload.get("eligible_route_options"))
        if isinstance(option["model"], str) and option.get("harness") in aliases | {None}
    }


def recipe_table(
    payload: dict,
    harness: str,
    offered: list[str],
    expected: list[str],
    checks: dict,
    workspace_models: list[str] | None = None,
) -> dict:
    from ucode.constants import ROUTER_HARNESS_CLAUDE_CODE
    from ucode.smart_routing.route_validation import _route_options

    aliases = {harness, ROUTER_HARNESS_CLAUDE_CODE} if harness == "claude" else {harness}
    offered_keys = {model_key(value) for value in offered}
    workspace_keys = {
        model_key(value)
        for value in (workspace_models if workspace_models is not None else offered)
    }
    rows = []
    for key, status in (
        ("eligible_route_options", "eligible"),
        ("ineligible_route_options", "ineligible"),
        ("available_route_options", "not offered by this session"),
    ):
        for option in _route_options(payload.get(key), with_reason=True):
            if option.get("harness") not in aliases | {None}:
                continue
            model = option["model"]
            if not isinstance(model, str):
                continue
            if key == "available_route_options" and model_key(model) in offered_keys:
                continue
            if key == "eligible_route_options":
                status = (
                    "recipe uses and your session offers"
                    if model_key(model) in offered_keys
                    else "recipe could use, workspace has it, but session does not offer"
                    if model_key(model) in workspace_keys
                    else "recipe eligible but not in workspace"
                )
            checked = checks.get(model_key(model), {})
            rows.append(
                {
                    "status": status,
                    "model": model,
                    "reason": option.get("reason")
                    or (
                        "Run ug configure to refresh session models."
                        if key == "eligible_route_options" and model_key(model) not in offered_keys
                        else ""
                    ),
                    "priced": checked.get("priced"),
                    "callable": checked.get("callable"),
                }
            )
    for model in expected:
        if model_key(model) not in offered_keys:
            rows.append(
                {
                    "status": "expected by demo but not in workspace"
                    if model_key(model) not in workspace_keys
                    else "expected by demo but missing from session",
                    "model": model,
                    "reason": "manifest expectation",
                    "priced": None,
                    "callable": None,
                }
            )
    lists_returned = any(
        isinstance(payload.get(key), list)
        for key in ("eligible_route_options", "ineligible_route_options", "available_route_options")
    )
    notice = ""
    if payload.get("is_supported") is True and not lists_returned:
        notice = f"Router accepted {len(offered)} options; recipe model list not returned by the gateway."
    elif "eligible_route_options" not in payload:
        notice = "Eligible recipe model list not returned by the gateway."
    return {
        "rows": rows,
        "notice": notice,
        "available_options_returned": "available_route_options" in payload,
        "caveat": "Recipe models absent from the workspace are unknowable without the demo expected list. Validation covers the union inventory, not proof that the native session subset is supported.",
    }


class WorkspaceGateway:
    """Gateway for a confirmed workspace; source reconfiguration requires separate consent."""

    def __init__(
        self, state: dict | None = None, *, workdirs: tuple[Path, ...] | None = None
    ) -> None:
        from ucode.state import load_state

        self.state = state if state is not None else load_state()
        self.workdirs = workdirs
        self.workspace_info: dict = {}
        self._token: str | None = None
        self._providers: dict[str, str | None] = {}
        self._billing_aliases: dict[str, str] = {}

    def prepare_workspace(self, *, interactive: bool, yes: bool, confirm, announce) -> dict:
        from ucode.smart_routing.demo.workspace_setup import prepare_workspace

        state, info, token = prepare_workspace(
            self.state, interactive=interactive, yes=yes, confirm=confirm, announce=announce
        )
        self.state, self.workspace_info, self._token = state, info, token
        return info

    def source(self, harness: str, model: str | None = None) -> SourceConfiguration:
        if harness != "claude" or not self.workdirs:
            return source_configuration(self.state, harness, model)
        sources = [
            source_configuration(self.state, harness, model, cwd=cwd) for cwd in self.workdirs
        ]
        return SourceConfiguration(
            harness,
            "; ".join(dict.fromkeys(source.description for source in sources)),
            all(source.databricks_hosted for source in sources),
            sources[0].configure_argv,
            tuple(dict.fromkeys(value for source in sources for value in source.models)),
        )

    def routing_ready(self, harness: str) -> tuple[bool, str]:
        if harness != "claude":
            return True, "Native hook policy check is Claude-specific."
        answers = [on_routing_readiness(cwd) for cwd in (self.workdirs or (None,))]
        return all(ok for ok, _ in answers), "; ".join(
            dict.fromkeys(detail for _, detail in answers)
        )

    def tagging_supported(self, harness: str) -> bool:
        from ucode.agents import claude, codex
        from ucode.config_io import read_toml_safe
        from ucode.constants import AI_GATEWAY_REQUEST_TAGS_HEADER
        from ucode.managed_files import published_agent_config_used

        if harness == "claude":
            return claude.header_mod_active()
        profile = read_toml_safe(codex.CODEX_CONFIG_PATH)
        headers = codex._managed_provider_headers(profile) or {}
        return not (
            published_agent_config_used()
            or codex._requirements_locks_provider()
            or any(key.casefold() == AI_GATEWAY_REQUEST_TAGS_HEADER.casefold() for key in headers)
        )

    def reconfigure(self, harness: str) -> None:
        from ucode.cli import configure_workspace_command
        from ucode.custom_oauth import state_cli_profile
        from ucode.state import load_state
        from ucode.workspace import state_workspace_key

        workspace = state_workspace_key(self.state)
        if not workspace:
            raise ValueError("Configure an installed workspace first: ug configure")
        from ucode.agents import claude, codex
        from ucode.managed_files import request_explicit_managed_writes

        # Match the ordinary configure callback after the separate reconfiguration consent.
        claude.request_explicit_configure()
        codex.request_explicit_configure()
        request_explicit_managed_writes()
        configure_workspace_command(
            tool=harness,
            workspaces=[(workspace, state_cli_profile(self.state))],
            model_location="system.ai",
            use_pat=bool(self.state.get("use_pat")),
            custom_oauth=self.state.get("custom_oauth"),
        )
        self.state = load_state()
        self._token = None
        self._providers.clear()

    def _credentials(self) -> tuple[str, str]:
        from ucode.workspace import activate_state, state_workspace_key

        activate_state(self.state)
        workspace = state_workspace_key(self.state)
        if not workspace:
            raise RuntimeError("No installed workspace. Run ug configure before using the demo.")
        if self.workspace_info and workspace != self.workspace_info.get("workspace"):
            raise RuntimeError("Workspace changed after confirmation; model checks were skipped.")
        if self._token is None:
            self._token = noninteractive_token(self.state, workspace)
        return workspace, self._token

    def inventory(self, harness: str, model: str | None) -> HarnessInventory:
        from ucode import databricks
        from ucode.agents import claude, codex
        from ucode.codex_config import catalog_slugs, custom_catalog_models
        from ucode.smart_routing import v2
        from ucode.smart_routing.codex_hooks import routing_models
        from ucode.smart_routing.codex_routing import codex_route_options
        from ucode.state import get_model_location, get_provider_service

        workspace, token = self._credentials()
        binary = executable(harness)
        from ucode.os_compatibility.subprocess_cross_os import run

        version_result = run([binary, "--version"], capture_output=True, text=True, timeout=15)
        version = version_result.stdout.strip()
        module = claude if harness == "claude" else codex
        parsed = module._parse_version(version)
        version_ok = parsed is not None and (
            parsed >= claude.MINIMUM_CLAUDE_VERSION
            if harness == "claude"
            else codex._smart_routing_version_supported(version)
        )
        provider = get_provider_service(self.state, harness)
        parent = get_model_location(self.state, harness)
        self._providers[harness] = provider
        if self.state.get(f"{harness}_relayed"):
            raise RuntimeError(
                "Subscription-relayed agents cannot establish gateway cost/routing parity for this demo."
            )
        defaults: list[str] = []
        if harness == "claude":
            picker = v2._model_picker_catalog()
            catalog = picker or databricks.list_anthropic_model_catalog(
                workspace, token, parent_schema=parent, provider=provider
            )
            if catalog.error_msg:
                raise RuntimeError(catalog.error_msg)
            listed = catalog.model_ids
            routes = [value for value, _ in v2._claude_route_options(listed)]
            mains = []
            for cwd in self.workdirs or (None,):
                settings = effective_claude_settings(cwd)
                env = settings.get("env", {})
                for family in databricks.ANTHROPIC_FAMILIES:
                    value = env.get(f"ANTHROPIC_DEFAULT_{family.upper()}_MODEL")
                    if isinstance(value, str) and value:
                        defaults.append(claude.resolve_picker_model_id(value, env))
                native_default = (
                    claude.settings_default_model(self.state)
                    if cwd is None
                    else claude.settings_default_model(self.state, cwd=cwd)
                )
                main = (
                    model or native_default or env.get("ANTHROPIC_MODEL") or settings.get("model")
                )
                mains.append(
                    claude.resolve_picker_model_id(main, env) if isinstance(main, str) else None
                )
            if len(set(mains)) != 1:
                raise ValueError(
                    "Demo workdirs resolve different native main models; pass --model to choose a shared baseline."
                )
            main = mains[0]
            configured = claude.CLAUDE_SETTINGS_PATH.is_file()
        else:
            external = codex.configured_external_catalog([])
            if provider or parent:
                catalog = databricks._fetch_codex_model_catalog(
                    workspace,
                    token,
                    source=databricks.CodexCatalogSource.PROVIDER
                    if provider
                    else databricks.CodexCatalogSource.PARENT_SCHEMA,
                    identifier=provider or parent or "",
                )
                listed = catalog_slugs(catalog)
            else:
                listed = (
                    (external.models if external else None)
                    or custom_catalog_models()
                    or routing_models(self.state)
                )
            routes = [value for value, _ in codex_route_options(listed)]
            # The OFF arm can use a native bundled default; a catalog's first row does not prove it.
            main = model or codex.settings_default_model(self.state)
            configured = codex.CODEX_CONFIG_PATH.is_file()
        return HarnessInventory(
            version,
            version_result.returncode == 0 and version_ok and configured,
            workspace,
            main,
            list(dict.fromkeys(defaults)),
            routes,
            list(listed),
            ""
            if version_ok and configured
            else "missing configuration or unsupported harness version",
        )

    def system_models(self) -> list[str]:
        from ucode.databricks import list_model_services

        models, reason = list_model_services(*self._credentials())
        if reason:
            raise RuntimeError(reason)
        return models

    def select_worker(self, harness: str, task: str, models: list[str]):
        from ucode import metrics
        from ucode.databricks import workspace_origin
        from ucode.smart_routing import routing

        workspace, token = self._credentials()
        from ucode.smart_routing import config

        resolved = config.resolve_environment(config.with_default_version(), agent=harness)
        with metrics.subagent_routing():
            choice, error = routing.select_route(
                workspace_origin(workspace),
                token,
                task,
                routing.route_options_for(models, harness),
                router_name=routing.configured_router_name(),
                provider=self._providers.get(harness),
                attribution_headers=routing.attribution_headers(harness),
                policy_version=routing.configured_policy_version(resolved),
                latest_user_instruction=task,
            )
        if not choice or choice.model not in models:
            raise RuntimeError(error or "The router did not select an offered model.")
        return choice

    def hosted(self, model: str) -> tuple[bool | None, str]:
        from ucode.databricks import get_model_service, model_service_destination_models
        from ucode.smart_routing.v2 import _savings_model_service

        name = _savings_model_service(model)
        if name is None:
            return False, "Not a gateway model service id."
        if name.startswith("system.ai.") or name in self._billing_aliases:
            return True, "Databricks-hosted gateway model service."
        workspace, token = self._credentials()
        service, reason = get_model_service(name, workspace, token)
        if reason or service is None:
            return None, reason or "Could not inspect model-service destinations."
        targets = model_service_destination_models(service, pay_per_token_only=True)
        hosted = bool(targets and all(target.startswith("system.ai.") for target in targets))
        return (
            hosted,
            "Databricks-hosted UC model service."
            if hosted
            else "External/custom model-service destinations.",
        )

    def prices(self, models: list[str]) -> dict[str, ModelPrice]:
        from dataclasses import replace

        from ucode.databricks import fetch_endpoint_rates
        from ucode.smart_routing.pricing import prices_from_endpoint_rates
        from ucode.smart_routing.v2 import _savings_billing_models, _savings_model_service

        workspace, token = self._credentials()
        services = list(
            dict.fromkeys(name for model in models if (name := _savings_model_service(model)))
        )
        aliases, _unavailable = _savings_billing_models(workspace, token, services)
        self._billing_aliases.update(aliases)
        hosted = sorted(
            {name for name in services if name.startswith("system.ai.")} | set(aliases.values())
        )
        if not hosted:
            return {}
        rates, reason = fetch_endpoint_rates(workspace, token, hosted)
        if reason:
            raise RuntimeError(reason)
        prices = prices_from_endpoint_rates(rates)
        by_model = {model_key(name): price for name, price in prices.items()}
        for name, billing_model in aliases.items():
            if (price := by_model.get(model_key(billing_model))) is not None:
                prices[name] = replace(price, billing_model=billing_model)
        return prices

    def probe(self, harness: str, model: str) -> str | None:
        from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER
        from ucode.databricks import _http_post_json, build_tool_base_url, workspace_origin
        from ucode.smart_routing.pricing import _CONTEXT_SUFFIX_RE

        workspace, token = self._credentials()
        base = build_tool_base_url(harness, workspace_origin(workspace))
        headers = (
            {MODEL_PROVIDER_SERVICE_HEADER: self._providers[harness]}
            if self._providers.get(harness)
            else {}
        )
        if harness == "claude":
            headers["anthropic-version"] = "2023-06-01"
            body = {
                "model": _CONTEXT_SUFFIX_RE.sub("", model),
                "max_tokens": 16 if model.startswith("system.ai.") else 1,
                "messages": [{"role": "user", "content": "Say OK."}],
            }
            path = "/v1/messages"
        else:
            body = {
                "model": _CONTEXT_SUFFIX_RE.sub("", model),
                "max_output_tokens": 16,
                "input": "Say OK.",
            }
            path = "/responses"
        payload, reason = _http_post_json(base + path, token, body, headers=headers, timeout=45)
        if reason:
            return reason
        if not isinstance(payload, dict) or not isinstance(payload.get("usage"), dict):
            return "Probe returned no inference usage."
        return None

    def validate(self, harness: str, models: list[str]) -> tuple[dict, str | None]:
        from ucode.smart_routing import route_validation, routing

        workspace, token = self._credentials()
        options = routing.route_options_for(models, harness)
        payload, reason = route_validation.inspect_route_options(
            workspace,
            token,
            options,
            router_name=routing.configured_router_name(),
            provider=self._providers.get(harness),
        )
        return payload if isinstance(payload, dict) else {"raw": payload}, reason
