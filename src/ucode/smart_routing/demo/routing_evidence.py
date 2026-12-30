"""Positive routing evidence from this launch, not the requested command flag."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from ucode.smart_routing.session_env import (
    routing_enabled_from_overrides,
    validate_overrides,
    validation_result_path,
)
from ucode.smart_routing.v2 import CLAUDE_ROUTING_PLUGIN_NAME


@dataclass
class RoutingEvidence:
    workdir: Path
    started_at: float
    session_id: str | None = None
    plugin: Path | None = None
    init_verified: bool = False
    validation_accepted: bool = False
    controls_on: bool = False
    disabled_reason: str | None = None
    decisions: set[str] = field(default_factory=set)
    runtime_receipts: dict[str, dict] = field(default_factory=dict)

    def observe_init(self, event: dict) -> None:
        if event.get("type") == "result" and isinstance(event.get("session_id"), str):
            self.session_id = event["session_id"]
        if event.get("type") != "system" or event.get("subtype") != "init":
            return
        session = event.get("session_id")
        cwd = event.get("cwd")
        if isinstance(session, str):
            self.session_id = session
        if (
            not isinstance(session, str)
            or not isinstance(cwd, str)
            or Path(cwd).resolve() != self.workdir.resolve()
        ):
            return
        self.session_id = session
        agents = event.get("agents")
        plugins = event.get("plugins")
        if not isinstance(agents, list) or not isinstance(plugins, list):
            return
        prefix = f"{CLAUDE_ROUTING_PLUGIN_NAME}:"
        roles = [
            name[len(prefix) :]
            for name in agents
            if isinstance(name, str)
            and name.startswith(prefix)
            and re.fullmatch(r"[A-Za-z0-9_-]+", name[len(prefix) :])
        ]
        for entry in plugins:
            if (
                not isinstance(entry, dict)
                or entry.get("name") != CLAUDE_ROUTING_PLUGIN_NAME
                or not isinstance(entry.get("path"), str)
            ):
                continue
            plugin = Path(entry["path"])
            if (
                not plugin.is_absolute()
                or plugin.name != "plugin"
                or not plugin.parent.name.startswith("claude-v2-")
            ):
                continue
            try:
                manifest_path = plugin / ".claude-plugin" / "plugin.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                fresh = manifest_path.stat().st_mtime >= self.started_at
                if (
                    not fresh
                    or manifest.get("name") != CLAUDE_ROUTING_PLUGIN_NAME
                    or not any((plugin / "agents" / f"{role}.md").is_file() for role in roles)
                ):
                    continue
            except (OSError, ValueError, AttributeError):
                continue
            self.plugin, self.init_verified = plugin, True
            self.refresh_controls()

    def refresh_controls(self) -> None:
        from ucode.smart_routing.claude_routing import CANARY_PATH

        canary = (
            self.plugin.parent.parent / CANARY_PATH.name if self.plugin is not None else CANARY_PATH
        )
        try:
            record = json.loads(canary.read_text(encoding="utf-8"))
            if (
                isinstance(self.session_id, str)
                and self.session_id
                and isinstance(record, dict)
                and record.get("session_id") == self.session_id
                and isinstance(record.get("at"), int | float)
                and record["at"] >= self.started_at
            ):
                self.runtime_receipts["session_start_hook"] = {
                    "path": str(canary),
                    "session_id": self.session_id,
                    "at": record["at"],
                }
        except (OSError, ValueError):
            pass
        if self.plugin is None:
            return
        controls = self.plugin.parent / "env.json"
        try:
            overrides = json.loads(controls.read_text(encoding="utf-8"))
            if not isinstance(overrides, dict):
                return
            self.controls_on = routing_enabled_from_overrides(validate_overrides(overrides))
            if not self.controls_on:
                self.disabled_reason = "Launch-scoped routing controls are OFF."
            verdict = json.loads(validation_result_path(controls).read_text(encoding="utf-8"))
            if isinstance(verdict, dict) and verdict.get("routing_disabled") is True:
                self.disabled_reason = "Routing disabled by launch-time validation."
            elif isinstance(verdict, dict) and verdict.get("routing_disabled") is False:
                self.validation_accepted = True
        except FileNotFoundError:
            # The launcher removes these temporary files on exit; retain already captured proof.
            pass
        except (OSError, ValueError):
            self.disabled_reason = "Routing state is unreadable or invalid; routing is not proven."

    def observe_records(self, records: list[dict]) -> None:
        for record in records:
            at = record.get("at")
            if (
                record.get("session_id") != self.session_id
                or not isinstance(at, int | float)
                or at < self.started_at
            ):
                continue
            if record.get("routing_disabled") is True:
                self.disabled_reason = "Routing disabled by launch-time validation."
            # A fail-closed denial row (`unselected`) selected no model, so it proves no routing.
            if (
                record.get("type") == "decision"
                and isinstance(record.get("selected_model"), str)
                and record.get("unselected") is not True
            ):
                self.decisions.add(
                    str(record.get("decision_id") or json.dumps(record, sort_keys=True))
                )
        self.refresh_controls()

    def document(self, *, spawn_count: int = 0) -> dict:
        proven = bool(self.decisions or self.runtime_receipts) and self.disabled_reason is None
        not_exercised = not proven and not self.disabled_reason and spawn_count == 0
        state = (
            "disabled"
            if self.disabled_reason
            else "enabled_with_decisions"
            if proven and self.decisions
            else "enabled_with_runtime_hook"
            if proven
            else "enabled_not_exercised"
            if not_exercised
            else "routing_not_proven"
        )
        reason = self.disabled_reason or (
            "routing enabled but not exercised: no subagent spawns"
            if not_exercised
            else "Routing enabled with session-scoped decisions."
            if self.decisions
            else "Routing enabled: SessionStart routing hook wrote a fresh receipt for this session."
            if proven
            else "Routing not proven: spawned subagents but no genuine session routing decision or runtime hook record exists."
        )
        return {
            "enabled_proven": proven,
            "state": state,
            "decision_count": len(self.decisions),
            "spawn_count": spawn_count,
            "session_id": self.session_id,
            "runtime_receipts": list(self.runtime_receipts.values()),
            "launch_scoped_plugin": str(self.plugin) if self.plugin is not None else None,
            "init_agents_verified": self.init_verified,
            "validation_accepted": self.validation_accepted,
            "reason": reason,
        }
