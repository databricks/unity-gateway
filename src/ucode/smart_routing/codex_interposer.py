from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from ucode.config_io import atomic_write_json
from ucode.constants import AGENT_CODEX, CODEX_HOSTED_MODELS, match_codex_hosted_model
from ucode.smart_routing import codex_routing, codex_savings, routing, session_env
from ucode.smart_routing.attachment_context import routing_payload_within
from ucode.smart_routing.codex_auto import CodexAutoPicker
from ucode.smart_routing.codex_launch import CodexLaunch
from ucode.smart_routing.codex_metadata import RoutingMetadata, native_subagent_start
from ucode.smart_routing.codex_smart_router import (
    CodexFeedbackInput,
    CodexSmartRouter,
    ValidateModelList,
)

SETTINGS_UPDATED = "thread/settings/updated"
SETTINGS_UPDATE = "thread/settings/update"
ITEM_STARTED = "item/started"
ITEM_COMPLETED = "item/completed"
TURN_START = "turn/start"
TURN_STEER = "turn/steer"
TURN_STARTED = "turn/started"
TURN_COMPLETED = "turn/completed"

# Called with the first turn's prompt and its thread id.
RouteDecisionFn = Callable[[str, str | None], tuple[routing.RoutingDecision | None, str | None]]
SwitchMessageFn = Callable[[str, str, str | None], str]
TokenProvider = Callable[[], str]


def _prompt_from_turn(params: dict) -> str | None:
    """Extract the plaintext portions of a Codex ``turn/start`` input."""
    raw_input = params.get("input")
    if isinstance(raw_input, str):
        return raw_input if raw_input.strip() else None
    if not isinstance(raw_input, list):
        return None

    parts: list[str] = []
    for item in raw_input:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    prompt = "\n".join(part for part in parts if part.strip())
    return prompt or None


@dataclass
class TuiFrameResult:
    frame: str
    needs_settings_update: bool


@dataclass
class _EffortPlan:
    """The effort armed for one routed turn, and what to restore afterwards.

    A null effort cannot clear the override, so the restore keeps a concrete
    value: the user's, else the model's catalog default. The thread is pinned
    because other threads' frames overwrite the session-wide settings snapshot.
    """

    routed: str
    restore: str
    thread_id: str | None
    settings: dict | None
    # The thread's effort before the route. A rejected apply leaves it in place, so
    # the turn's mirror must carry it rather than the routed level.
    pre_route: str | None = None
    # A rejected apply leaves the pre-route effort in the snapshot, which must not be
    # read as the user changing effort mid-turn.
    rejected: bool = False


class _Session:
    def __init__(
        self,
        target_model: str | None,
        log: Callable[[str], None],
        switch_message: str | None = None,
        available_models: list[str] | None = None,
        route_decision: RouteDecisionFn | None = None,
        switch_message_fn: SwitchMessageFn | None = None,
        record_user_instruction: Callable[[str | None], None] | None = None,
        bundled_catalog: bool = True,
        session_controls: Path | None = None,
    ) -> None:
        self.target = target_model
        self.bundled_catalog = bundled_catalog
        self.available_models = list(available_models or [])
        self.log = log
        self.switch_message = switch_message
        self.route_decision = route_decision
        self.switch_message_fn = switch_message_fn
        self.record_user_instruction = record_user_instruction
        self.session_controls = session_controls
        self.subagents: dict[str, dict] = {}
        self.thread_id: str | None = None
        self.settings: dict | None = None
        self.first_turn_seen = False
        self.switch_pending = False
        self.notice_pending = False
        self.injected = False
        self.settings_update_id: str | None = None
        self.settings_update_event: asyncio.Event = asyncio.Event()
        # on_tui_frame runs on a worker thread while on_engine_frame runs on the
        # loop, so the effort-plan reads and writes made there hold this lock. The
        # router's network call stays outside it.
        self._lock = threading.Lock()
        self.effort_plan: _EffortPlan | None = None
        self.route_model_changed = False
        self.upstream_requests: list[dict] = []
        self.tui_injections: list[dict] = []
        self.settings_update_retry: dict | None = None
        self.retry_update_id: str | None = None
        self.notice_args: tuple[str, str] | None = None
        # Each thread's own effort, so a route's restore never reads another thread's.
        self.thread_efforts: dict[str, Any] = {}
        # Levels each model reports in model/list; an empty tuple means it takes none.
        self.model_efforts: dict[str, tuple[str, ...]] = {}
        # model/list responses flowing engine->TUI, indexed for the restore default.
        self.model_default_efforts: dict[str, str] = {}

    @property
    def routed_effort(self) -> str | None:
        """The effort armed for the routed turn, if one is."""
        return self.effort_plan.routed if self.effort_plan is not None else None

    @property
    def effort_restore(self) -> str | None:
        return self.effort_plan.restore if self.effort_plan is not None else None

    def _record_root_model(self, thread_id: str | None, model: str | None) -> None:
        # The Auto picker rewrites settings frames to its synthetic id for the TUI
        # chip before the interposer sees them, so that id never displaces the
        # recorded launch model.
        if (
            not model
            or not thread_id
            or model == session_env.AUTO_MODEL
            or model.startswith("ug-auto-")
        ):
            return
        from ucode.smart_routing import orchestrator

        orchestrator.record_session_root_model({"session_id": thread_id}, model, agent="codex")

    def on_tui_frame(self, raw: str) -> TuiFrameResult:
        try:
            msg = json.loads(raw)
        except ValueError:
            return TuiFrameResult(raw, needs_settings_update=False)
        if not isinstance(msg, dict):
            return TuiFrameResult(raw, needs_settings_update=False)
        params = msg.get("params")
        method = msg.get("method")
        if (
            self.record_user_instruction is not None
            and method in (TURN_START, TURN_STEER)
            and isinstance(params, dict)
        ):
            # Steers without text keep the original turn's words standing.
            instruction = _prompt_from_turn(params)
            if method == TURN_START or instruction is not None:
                self.record_user_instruction(instruction)
        # The first turn's routing call is network I/O, so it runs before the
        # lock; on_tui_frame is the only writer of first_turn_seen and its
        # calls are awaited one frame at a time.
        route: tuple[routing.RoutingDecision | None, str | None] | None = None
        no_prompt = False
        if method == TURN_START and isinstance(params, dict) and not self.first_turn_seen:
            from ucode.smart_routing import orchestrator

            orchestrator.clear_session_root_model(
                {"session_id": params.get("threadId")}, agent="codex"
            )
        if (
            method == TURN_START
            and isinstance(params, dict)
            and not self.first_turn_seen
            and self.route_decision is not None
        ):
            prompt = _prompt_from_turn(params)
            if prompt is None:
                no_prompt = True
            else:
                thread_id = params.get("threadId")
                route = self.route_decision(
                    prompt, thread_id if isinstance(thread_id, str) else None
                )
                from ucode.smart_routing import orchestrator

                orchestrator.record_codex_first_prompt_decision(
                    params.get("threadId"), prompt, route[0]
                )
        with self._lock:
            return self._on_tui_frame_locked(msg, params, method, route, no_prompt, raw)

    def _on_tui_frame_locked(
        self,
        msg: dict,
        params: Any,
        method: Any,
        route: tuple[routing.RoutingDecision | None, str | None] | None,
        no_prompt: bool,
        raw: str,
    ) -> TuiFrameResult:
        if method == SETTINGS_UPDATE and isinstance(params, dict):
            self._user_takes_effort_ownership(params)
        if method == TURN_START and isinstance(params, dict):
            if isinstance(params.get("threadId"), str):
                self.thread_id = params["threadId"]
            if self.first_turn_seen:
                plan = self.effort_plan
                # Only the routed thread's own next turn consumes the restore;
                # child threads keep their frames and effort untouched.
                if (
                    plan is not None
                    and isinstance(plan.thread_id, str)
                    and params.get("threadId") == plan.thread_id
                ):
                    # The routed turn ended without a completion reaching this
                    # proxy, so the next turn must not inherit its effort — not
                    # through the re-sent settings, nor through this frame's mirror.
                    self._queue_effort_restore(plan)
                    collab = params.get("collaborationMode")
                    settings = collab.get("settings") if isinstance(collab, dict) else None
                    # Only the routed mirror is replaced; a different effort in this
                    # turn's collaboration mode is the user's choice.
                    if (
                        isinstance(settings, dict)
                        and settings.get("reasoning_effort") == plan.routed
                    ):
                        settings["reasoning_effort"] = plan.restore
                        return TuiFrameResult(json.dumps(msg), needs_settings_update=False)
                return TuiFrameResult(raw, needs_settings_update=False)
            self.first_turn_seen = True
            if no_prompt:
                self.log("[ROUTE] first turn had no plaintext prompt; keeping current model")
                return TuiFrameResult(raw, needs_settings_update=False)
            if route is not None:
                decision, reason = route
                if decision is None:
                    self.log(f"[ROUTE] selection failed; keeping current model: {reason}")
                    return TuiFrameResult(raw, needs_settings_update=False)
                decision = replace(
                    decision,
                    model=codex_routing.codex_model_id(
                        decision.model, bundled_catalog=self.bundled_catalog
                    ),
                )
                self.target = decision.model
                self._plan_routed_effort(decision.reasoning_effort, params)
                self._record_root_model(self.thread_id, self.target)
                if self.switch_message_fn is not None:
                    # The notice names the effort only when it is actually applied.
                    shown_model = decision.canonical_model or decision.model
                    self.notice_args = (shown_model, decision.rationale)
                    self.switch_message = self.switch_message_fn(
                        shown_model, decision.rationale, self.routed_effort
                    )
                self.notice_pending = self.switch_message is not None
                self.log(f"[ROUTE] selected {decision.model!r}; rationale={decision.rationale!r}")
            old = params.get("model")
            model_changed = self.target is not None and old != self.target
            if model_changed or self.routed_effort is not None:
                collab = params.get("collaborationMode")
                collab_settings = collab.get("settings") if isinstance(collab, dict) else None
                if model_changed:
                    params["model"] = self.target
                    if isinstance(collab_settings, dict) and isinstance(
                        collab_settings.get("model"), str
                    ):
                        collab_settings["model"] = self.target
                    self.log(f"[REWRITE] model {old!r} -> {self.target!r}")
                mutated = model_changed
                self.route_model_changed = model_changed
                if self.routed_effort is not None and isinstance(collab_settings, dict):
                    # The app-server re-derives settings from the turn's
                    # collaboration mode, so the routed effort is mirrored there.
                    collab_settings["reasoning_effort"] = self.routed_effort
                    mutated = True
                # Effort-only routes reach the app-server through the same
                # settings update as the model switch, so they share its flag.
                self.switch_pending = True
                return TuiFrameResult(
                    json.dumps(msg) if mutated else raw, needs_settings_update=True
                )
        return TuiFrameResult(raw, needs_settings_update=False)

    def _user_takes_effort_ownership(self, params: dict) -> None:
        """An explicit user effort edit — even a repeat of the routed value — is theirs
        from then on; the restore never runs over it."""
        plan = self.effort_plan
        if plan is None or params.get("effort") is None:
            return
        if not isinstance(plan.thread_id, str) or params.get("threadId") != plan.thread_id:
            return
        self.log(
            f"[ROUTE] user set effort to {params['effort']!r} mid-session; routed effort "
            "not restored"
        )
        self.effort_plan = None

    def _plan_routed_effort(self, routed_effort: str | None, params: dict) -> None:
        """Arm the effort for the routed turn, unless an explicit one is set or no
        concrete value can be restored afterwards."""
        collab = params.get("collaborationMode")
        collab_settings = collab.get("settings") if isinstance(collab, dict) else None
        routed_thread = params.get("threadId") or self.thread_id
        # The TUI mirrors the thread's current effort into collaboration mode, so only a
        # value that differs from it is the user's explicit choice.
        known = self.thread_efforts.get(routed_thread) if isinstance(routed_thread, str) else None
        mirrored = (
            collab_settings.get("reasoning_effort") if isinstance(collab_settings, dict) else None
        )
        explicit = params.get("effort") is not None or (mirrored is not None and mirrored != known)
        if not routed_effort or explicit:
            return
        supported = self._supported_efforts(self.target) or ()
        routed_effort = routing.nearest_effort(routed_effort, supported)
        if routed_effort is None:
            self.log(f"[ROUTE] routed effort not applied: {self.target!r} reports no level")
            return
        if isinstance(routed_thread, str) and routed_thread in self.thread_efforts:
            pre_route = self.thread_efforts[routed_thread]
        else:
            pre_route = self.settings.get("effort") if isinstance(self.settings, dict) else None
        restore = pre_route if isinstance(pre_route, str) and pre_route else None
        # The restore lands on the routed model, so a pre-route value it rejects
        # falls back to that model's own default.
        if restore is not None and restore not in supported:
            self.log(f"[ROUTE] pre-route effort {restore!r} not taken by {self.target!r}")
            restore = None
        if restore is None:
            restore = self.model_default_efforts.get(self.target or "")
        if restore is None:
            self.log(
                f"[ROUTE] routed effort {routed_effort!r} not applied: no restorable "
                "pre-route effort or model default known"
            )
            return
        if restore == routed_effort:
            return
        thread_id = params.get("threadId")
        self.effort_plan = _EffortPlan(
            routed=routed_effort,
            restore=restore,
            thread_id=thread_id if isinstance(thread_id, str) else self.thread_id,
            settings=dict(self.settings) if isinstance(self.settings, dict) else {},
            # Only a pre-route value the routed model takes can be mirrored back on a rejected apply.
            pre_route=pre_route if isinstance(pre_route, str) and pre_route in supported else None,
        )

    def take_upstream_requests(self) -> list[dict]:
        """Return and clear requests queued for the app-server by engine frames."""
        with self._lock:
            requests = self.upstream_requests
            self.upstream_requests = []
            return requests

    def take_tui_injections(self) -> list[dict]:
        """Return and clear notifications queued for the TUI by TUI-side frames."""
        with self._lock:
            injections = self.tui_injections
            self.tui_injections = []
            return injections

    def note_effort_applied(self) -> None:
        """Record the applied effort in the pinned snapshot so the restore is not
        read as a mid-turn change when no engine echo arrives."""
        plan = self.effort_plan
        if plan is None:
            return
        settings = dict(plan.settings) if isinstance(plan.settings, dict) else {}
        if self.target is not None:
            # The app-server keeps the routed model; a restore must not republish
            # the pre-route one from a stale snapshot.
            settings["model"] = self.target
        plan.settings = _with_effort_setting(settings, plan.routed)

    def on_engine_frame(self, raw: str) -> list[dict]:
        try:
            msg = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(msg, dict):
            return []
        with self._lock:
            return self._on_engine_frame_locked(msg)

    def _observe_subagents(self, method: object, params: dict) -> None:
        if self.session_controls is None:
            return
        thread = params.get("thread")
        if method == "thread/started" and isinstance(thread, dict):
            child, parent = thread.get("id"), thread.get("parentThreadId")
            if not isinstance(child, str) or not child or not isinstance(parent, str) or not parent:
                return
            self.subagents[child] = {
                "parent": parent,
                "name": thread.get("agentNickname") or thread.get("agentRole") or child,
                "model": thread.get("model"),
                "started": time.time(),
                "running": False,
            }
        elif method in (TURN_STARTED, TURN_COMPLETED):
            child = params.get("threadId")
            if not isinstance(child, str) or child not in self.subagents:
                return
            record = self.subagents[child]
            record["running"] = method == TURN_STARTED
            if method == TURN_STARTED:
                record["started"] = time.time()
        else:
            return
        try:
            atomic_write_json(self.session_controls.with_suffix(".subagents.json"), self.subagents)
        except (OSError, RuntimeError):
            self.log("[STATUS] Could not update subagent status")

    def _on_engine_frame_locked(self, msg: dict) -> list[dict]:
        params = msg.get("params")
        if not isinstance(params, dict):
            params = {}
        self._observe_subagents(msg.get("method"), params)
        result = msg.get("result")
        if not isinstance(result, dict):
            result = {}
        for src in (params, result):
            thread = src.get("thread")
            tid = src.get("threadId") or (thread.get("id") if isinstance(thread, dict) else None)
            if isinstance(tid, str):
                self.thread_id = tid
                # thread/start and thread/resume report the thread's effort before any
                # settings frame, so a mirrored effort is judged against it from the start.
                started = src.get("reasoningEffort")
                if isinstance(started, str) and started:
                    self.thread_efforts.setdefault(tid, started)
            ts = src.get("threadSettings")
            if isinstance(ts, dict):
                self.settings = ts
                if isinstance(tid, str):
                    self.thread_efforts[tid] = ts.get("effort")
                plan = self.effort_plan
                if plan is not None and tid == plan.thread_id:
                    # Track the routed thread's settings apart from the session-wide
                    # snapshot, which any thread's frame can overwrite.
                    plan.settings = ts
                if msg.get("method") == SETTINGS_UPDATED and isinstance(tid, str):
                    model = ts.get("model")
                    if isinstance(model, str):
                        self._record_root_model(tid, model)
        self._capture_model_default_efforts(result)
        if self.retry_update_id is not None and msg.get("id") == self.retry_update_id:
            self.retry_update_id = None
            self.settings_update_event.set()
        if (
            self.settings_update_id is not None
            and isinstance(msg.get("id"), str)
            and msg["id"] == self.settings_update_id
        ):
            self.settings_update_id = None
            self.settings_update_event.set()
            retry, self.settings_update_retry = self.settings_update_retry, None
            if isinstance(msg.get("error"), dict) and retry is not None:
                retry_id = f"ucode-route-{uuid.uuid4().hex}"
                self.upstream_requests.append(
                    {"id": retry_id, "method": SETTINGS_UPDATE, "params": retry}
                )
                # The turn waits for this retry too, so it cannot start on the rejected state.
                self.retry_update_id = retry_id
                self.settings_update_event.clear()
                self.log("[ROUTE] settings/update rejected; retrying the model switch alone")
            if isinstance(msg.get("error"), dict) and self.effort_plan is not None:
                # The routed frame's mirror still applies the effort, so an
                # immediate restore could race the turn/start this waiter is
                # about to forward; the turn's own completion restores it.
                self.effort_plan.rejected = True
                self.log("[ROUTE] settings/update rejected; effort restores with the turn")
                if self.switch_message_fn is not None and self.notice_args is not None:
                    # The notice was built before the apply settled; the thread never took the effort.
                    self.switch_message = self.switch_message_fn(*self.notice_args, None)
        plan = self.effort_plan
        if msg.get("method") == TURN_COMPLETED and plan is not None:
            return self._routed_effort_restore_injections(plan, params)
        if (
            msg.get("method") == TURN_STARTED
            and not self.injected
            and (self.switch_pending or self.notice_pending)
            and self.thread_id
        ):
            self.injected = True
            switch_pending = self.switch_pending
            self.switch_pending = False
            self.notice_pending = False
            injected: list[dict] = []
            if switch_pending:
                settings = dict(self.settings) if isinstance(self.settings, dict) else {}
                settings["model"] = self.target
                if self.effort_plan is not None:
                    # After a rejected apply the thread still holds its pre-route effort.
                    shown = (
                        self.effort_plan.pre_route
                        if self.effort_plan.rejected
                        else self.effort_plan.routed
                    )
                    if shown is not None:
                        settings = _with_effort_setting(settings, shown)
                    self.log(
                        f"[INJECT] {SETTINGS_UPDATED}: model -> {self.target!r}, "
                        f"effort -> {shown!r} (flip TUI chip)"
                    )
                else:
                    self.log(
                        f"[INJECT] {SETTINGS_UPDATED}: model -> {self.target!r} (flip TUI chip)"
                    )
                injected.append(
                    {
                        "method": SETTINGS_UPDATED,
                        "params": {"threadId": self.thread_id, "threadSettings": settings},
                    }
                )
            if self.switch_message:
                turn = params.get("turn")
                turn_id = turn.get("id") if isinstance(turn, dict) else None
                now_ms = int(time.time() * 1000)
                item = {
                    "type": "agentMessage",
                    "id": f"ucode-smart-router-{uuid.uuid4().hex}",
                    "text": self.switch_message,
                    "phase": None,
                    "memoryCitation": None,
                }
                self.log(f"[INJECT] agentMessage note (started+completed): {self.switch_message!r}")
                injected.append(
                    {
                        "method": ITEM_STARTED,
                        "params": {
                            "item": item,
                            "threadId": self.thread_id,
                            "turnId": turn_id,
                            "startedAtMs": now_ms,
                        },
                    }
                )
                injected.append(
                    {
                        "method": ITEM_COMPLETED,
                        "params": {
                            "item": item,
                            "threadId": self.thread_id,
                            "turnId": turn_id,
                            "completedAtMs": now_ms,
                        },
                    }
                )
            return injected
        return []

    def _capture_model_default_efforts(self, result: dict) -> None:
        """Index each model's reported efforts and default from model/list responses."""
        data = result.get("data")
        if not isinstance(data, list):
            return
        for entry in data:
            if not isinstance(entry, dict):
                continue
            levels = _reported_efforts(entry)
            default = entry.get("defaultReasoningEffort")
            for key in ("id", "model", "slug"):
                model = entry.get(key)
                if not isinstance(model, str) or not model:
                    continue
                if levels is not None:
                    self.model_efforts[model] = levels
                if isinstance(default, str) and default:
                    self.model_default_efforts[model] = default

    def _supported_efforts(self, model: str | None) -> tuple[str, ...] | None:
        """Efforts the model reports in model/list, else the catalog's hosted levels."""
        if model is None:
            return None
        listed = self.model_efforts.get(model)
        if listed is not None:
            return listed
        hosted = match_codex_hosted_model(model, CODEX_HOSTED_MODELS)
        return hosted.efforts if hosted else None

    def turn_frame_after_apply(self, frame: str) -> str:
        """The turn frame to forward once its apply has settled. A rejected apply left
        the thread on its pre-route effort, so the mirror must carry that instead."""
        with self._lock:
            plan = self.effort_plan
            if plan is None or not plan.rejected:
                return frame
            msg = json.loads(frame)
            params = msg.get("params")
            if not isinstance(params, dict) or params.get("threadId") != plan.thread_id:
                return frame
            collab = params.get("collaborationMode")
            settings = collab.get("settings") if isinstance(collab, dict) else None
            if not isinstance(settings, dict) or settings.get("reasoning_effort") != plan.routed:
                return frame
            if plan.pre_route is None:
                settings.pop("reasoning_effort")
            else:
                settings["reasoning_effort"] = plan.pre_route
            return json.dumps(msg)

    def abandon_settings_update(self) -> None:
        """Forget an update that got no answer in time, so a late error cannot reject the plan."""
        self.settings_update_id = None
        self.settings_update_retry = None

    def expect_settings_update(self, update_id: str, params: dict) -> None:
        """Track an in-flight settings update. A rejected update that carried an
        effort is retried for the model alone, so a bad effort cannot drop the switch."""
        self.settings_update_id = update_id
        has_effort = "effort" in params
        self.settings_update_retry = (
            {"threadId": params["threadId"], "model": params["model"]} if has_effort else None
        )

    def _queue_effort_restore(self, plan: _EffortPlan) -> None:
        """Queue the upstream restore and its TUI notice; the routed turn never ran.

        The restore is unconditional: the routed frame already went out with the
        effort mirrored, whether or not the update landed.
        """
        self.effort_plan = None
        if isinstance(plan.thread_id, str):
            self.upstream_requests.append(
                {
                    "id": f"ucode-route-effort-{uuid.uuid4().hex}",
                    "method": SETTINGS_UPDATE,
                    "params": {"threadId": plan.thread_id, "effort": plan.restore},
                }
            )
            # The TUI chip would otherwise keep showing the routed effort.
            settings = dict(plan.settings) if isinstance(plan.settings, dict) else {}
            self.tui_injections.append(
                {
                    "method": SETTINGS_UPDATED,
                    "params": {
                        "threadId": plan.thread_id,
                        "threadSettings": _with_effort_setting(settings, plan.restore),
                    },
                }
            )
            self.log(f"[ROUTE] restoring thread effort to {plan.restore!r} before the next turn")

    def _routed_effort_restore_injections(self, plan: _EffortPlan, params: dict) -> list[dict]:
        """Restore the routed thread's effort on its own turn/completed, unless the
        user changed it; the request goes to the app-server, the injection to the TUI."""
        if not isinstance(plan.thread_id, str) or params.get("threadId") != plan.thread_id:
            return []
        self.effort_plan = None
        settings = dict(plan.settings) if isinstance(plan.settings, dict) else {}
        current = settings.get("effort")
        if not plan.rejected and current != plan.routed:
            self.log(
                f"[ROUTE] routed effort {plan.routed!r} left at {current!r}; not restored "
                "over a mid-turn change"
            )
            return []
        self.upstream_requests.append(
            {
                "id": f"ucode-route-effort-{uuid.uuid4().hex}",
                "method": SETTINGS_UPDATE,
                "params": {"threadId": plan.thread_id, "effort": plan.restore},
            }
        )
        self.log(f"[ROUTE] restoring thread effort to {plan.restore!r} after the routed turn")
        settings = _with_effort_setting(settings, plan.restore)
        return [
            {
                "method": SETTINGS_UPDATED,
                "params": {"threadId": plan.thread_id, "threadSettings": settings},
            }
        ]


def _reported_efforts(entry: dict) -> tuple[str, ...] | None:
    """Reasoning levels from one model/list entry, or None when it reports none at all."""
    listed = entry.get("supportedReasoningEfforts")
    if not isinstance(listed, list):
        return None
    return tuple(
        option["reasoningEffort"]
        for option in listed
        if isinstance(option, dict)
        and isinstance(option.get("reasoningEffort"), str)
        and option["reasoningEffort"]
    )


def _with_effort_setting(settings: dict, effort: str) -> dict:
    """Return settings with the effort set, mirroring it into collaboration mode.

    Copies the nested collaboration dicts so the caller's snapshot is never mutated.
    """
    updated = dict(settings)
    updated["effort"] = effort
    collab = updated.get("collaborationMode")
    if isinstance(collab, dict):
        collab = dict(collab)
        inner = collab.get("settings")
        if isinstance(inner, dict):
            collab["settings"] = {**inner, "reasoning_effort": effort}
        updated["collaborationMode"] = collab
    return updated


def _first_turn_route_decision(
    workspace: str,
    token_provider: TokenProvider,
    available_models: list[str],
    *,
    log: Callable[[str], None],
    provider: str | None = None,
) -> RouteDecisionFn:
    """Route the first human turn, attaching the policy layer when a preset enabled it."""

    def route_decision(prompt: str, session_id: str | None = None):
        try:
            token = token_provider()
        except RuntimeError as exc:
            return None, f"could not refresh workspace auth: {exc}"
        # The first turn's own thread resolves its attachments; there is no
        # parent session to inherit items from.
        attachments, timeout = routing_payload_within(
            codex_routing.REQUEST_TIMEOUT_S, prompt, session_id, agent=AGENT_CODEX
        )
        return codex_routing.request_routing_decision(
            workspace,
            token,
            prompt,
            available_models,
            timeout=timeout,
            log=log,
            policy_version=routing.configured_policy_version(),
            latest_user_instruction=prompt,
            attachment_context=attachments,
            **({"provider": provider} if provider else {}),
        )

    return route_decision


async def _handle_tui(
    tui,
    upstream_uri: str,
    target_model: str | None,
    log,
    switch_message: str | None = None,
    available_models: list[str] | None = None,
    workspace: str | None = None,
    token_provider: TokenProvider | None = None,
    switch_message_fn: SwitchMessageFn | None = None,
    session_controls: Path | None = None,
    provider: str | None = None,
    auto_picker: bool = False,
    validate_model_list: ValidateModelList | None = None,
    startup_verdict: Future[dict] | None = None,
    ws_token: str | None = None,
    bundled_catalog: bool = True,
    launch: CodexLaunch | None = None,
) -> None:
    path = getattr(getattr(tui, "request", None), "path", "/") or "/"
    uri = upstream_uri.rstrip("/") + path
    log(f"[CONN] TUI connected (path={path}); dialing app-server {uri}")
    upstream_headers = {"Authorization": f"Bearer {ws_token}"} if ws_token else None
    route_decision: RouteDecisionFn | None = None
    if workspace is not None and token_provider is not None:
        # The first turn is the human's latest message; subagent spawns use `task`.
        route_decision = _first_turn_route_decision(
            workspace, token_provider, list(available_models or []), log=log, provider=provider
        )

    def record_user_instruction(instruction: str | None) -> None:
        # Only track turns while the policy layer is opted into, so the default
        # launch does no extra work or writes per turn.
        if session_controls is not None and routing.configured_policy_version():
            session_env.write_latest_user_instruction(session_controls, instruction)

    sess = _Session(
        target_model,
        log,
        switch_message,
        available_models,
        route_decision,
        switch_message_fn,
        record_user_instruction=record_user_instruction,
        bundled_catalog=bundled_catalog,
        session_controls=session_controls,
    )
    async with connect(uri, max_size=None, additional_headers=upstream_headers) as upstream:
        savings = None
        native_raw_requests: set[str | int] = set()
        native_raw_threads: set[str] = set()
        controller = (
            RoutingMetadata(session_controls, log) if session_controls is not None else None
        )
        smart_router = (
            CodexSmartRouter(session_controls, validate_model_list)
            if session_controls is not None
            else None
        )
        feedback_input = CodexFeedbackInput(tui.send)
        picker = (
            CodexAutoPicker(smart_router, feedback_input, upstream.send, tui.send, startup_verdict)
            if auto_picker and smart_router is not None
            else None
        )
        tool_tasks: set[asyncio.Task] = set()
        audit_tasks: set[asyncio.Task] = set()
        queued_frames: asyncio.Queue = asyncio.Queue()
        launch_requests: dict[str, asyncio.Future] = {}

        async def launch_request(method: str, params: dict) -> dict:
            request_id = f"ug-launch-{uuid.uuid4().hex}"
            future = asyncio.get_running_loop().create_future()
            launch_requests[request_id] = future
            try:
                await upstream.send(
                    json.dumps({"id": request_id, "method": method, "params": params})
                )
                return await asyncio.wait_for(future, timeout=10)
            finally:
                launch_requests.pop(request_id, None)

        def parse(frame) -> dict | None:
            if not isinstance(frame, str):
                return None
            try:
                message = json.loads(frame)
            except ValueError:
                return None
            return message if isinstance(message, dict) else None

        async def read_tui():
            assert controller is not None
            async for frame in tui:
                message = parse(frame)
                if message is not None and feedback_input.consume(message):
                    continue
                if message is not None and message.get("method") == "turn/interrupt":
                    params = message.get("params")
                    if (
                        isinstance(params, dict)
                        and isinstance(params.get("threadId"), str)
                        and (params.get("turnId") is None or isinstance(params.get("turnId"), str))
                    ):
                        turn_id = params.get("turnId")
                        if (
                            picker is not None
                            and picker.busy
                            and params["threadId"] == picker.thread_id
                        ):
                            # Auto prompts have private turn IDs, not the TUI's last inference ID.
                            turn_id = None
                        feedback_input.cancel(params["threadId"], turn_id)
                if message is not None and message.get("method") in (None, "turn/interrupt"):
                    await upstream.send(frame)
                else:
                    await queued_frames.put(frame)
            await queued_frames.put(None)

        async def tui_frames():
            if controller is None:
                async for frame in tui:
                    yield frame
                return
            while (frame := await queued_frames.get()) is not None:
                yield frame

        async def tui_to_app():
            async for frame in tui_frames():
                if isinstance(frame, str):
                    message = parse(frame)
                    if launch is not None and message is not None:
                        try:
                            await launch.before_tui(message, launch_request)
                        except (RuntimeError, TimeoutError) as exc:
                            await tui.send(
                                json.dumps(
                                    {
                                        "id": message.get("id"),
                                        "error": {
                                            "code": -32602,
                                            "message": f"Could not preserve native launch settings: {exc}",
                                        },
                                    }
                                )
                            )
                            continue
                    if controller is not None and message is not None:
                        assert smart_router is not None
                        if picker is not None and await picker.before_tui(message):
                            continue
                        smart_router.before_tui(message)
                        message = await controller.before_tui(message)
                        if savings is not None:
                            savings.submit("tui", message)
                            params = message.get("params")
                            if message.get("method") == "thread/start" and isinstance(params, dict):
                                if params.get("experimentalRawEvents") is True and type(
                                    message.get("id")
                                ) in (str, int):
                                    native_raw_requests.add(message["id"])
                                params["experimentalRawEvents"] = True
                        frame = json.dumps(message)
                    result = await asyncio.to_thread(sess.on_tui_frame, frame)
                    for request in sess.take_upstream_requests():
                        # A restore queued for the next turn must land before it starts.
                        await upstream.send(json.dumps(request))
                    for injection in sess.take_tui_injections():
                        await tui.send(json.dumps(injection))
                    if result.needs_settings_update and sess.thread_id:
                        # Only a model switch counts as a routed turn for savings;
                        # an effort-only route never changed the model.
                        if savings is not None and sess.route_model_changed:
                            savings.submit(
                                "route", {"thread": sess.thread_id, "model": sess.target}
                            )
                        update_id = f"ucode-route-{uuid.uuid4().hex}"
                        update_params = {"threadId": sess.thread_id, "model": sess.target}
                        if sess.routed_effort is not None:
                            update_params["effort"] = sess.routed_effort
                        update_req = json.dumps(
                            {
                                "id": update_id,
                                "method": SETTINGS_UPDATE,
                                "params": update_params,
                            }
                        )
                        sess.expect_settings_update(update_id, update_params)
                        log(
                            f"[ROUTE] sending {SETTINGS_UPDATE} model={sess.target!r}"
                            + (
                                f" effort={sess.routed_effort!r}"
                                if sess.routed_effort is not None
                                else ""
                            )
                            + " to app-server"
                        )
                        await upstream.send(update_req)
                        # The model-only retry shares the first wait's budget, so a rejected
                        # apply holds the turn for at most the one timeout.
                        budget_ends = time.monotonic() + 10
                        try:
                            await asyncio.wait_for(sess.settings_update_event.wait(), timeout=10)
                            log("[ROUTE] settings/update confirmed by app-server")
                        except TimeoutError:
                            sess.abandon_settings_update()
                            log("[ROUTE] settings/update timed out; forwarding turn/start anyway")
                        while sess.retry_update_id is not None:
                            for request in sess.take_upstream_requests():
                                await upstream.send(json.dumps(request))
                            try:
                                await asyncio.wait_for(
                                    sess.settings_update_event.wait(),
                                    timeout=max(0.0, budget_ends - time.monotonic()),
                                )
                            except TimeoutError:
                                sess.retry_update_id = None
                                log(
                                    "[ROUTE] model-only retry timed out; forwarding turn/start anyway"
                                )
                        for request in sess.take_upstream_requests():
                            await upstream.send(json.dumps(request))
                        sess.note_effort_applied()
                    await upstream.send(sess.turn_frame_after_apply(result.frame))
                else:
                    await upstream.send(frame)

        async def run_router_tool(message: dict):
            assert smart_router is not None
            response = await smart_router.call(message["params"])
            await upstream.send(json.dumps({"id": message["id"], "result": response}))

        def tool_done(task: asyncio.Task):
            tool_tasks.discard(task)
            if not task.cancelled() and (exc := task.exception()) is not None:
                log(f"[ERR] Smart Router tool: {type(exc).__name__}")

        async def record_native_start(payload: dict):
            assert controller is not None
            if await controller.enabled() is True:
                await asyncio.to_thread(
                    codex_routing.record_subagent_start, payload, claim_notice=False
                )

        def audit_done(task: asyncio.Task):
            audit_tasks.discard(task)
            if not task.cancelled() and (exc := task.exception()) is not None:
                log(f"[ERR] Subagent audit: {type(exc).__name__}")

        async def app_to_tui():
            async for frame in upstream:
                message = parse(frame)
                if message is not None and message.get("method") is None:
                    request_id = message.get("id")
                    future = (
                        launch_requests.get(request_id) if isinstance(request_id, str) else None
                    )
                    if future is not None:
                        if not future.done():
                            if "error" in message:
                                future.set_exception(RuntimeError(str(message["error"])))
                            else:
                                future.set_result(message.get("result") or {})
                        continue
                if controller is not None and message is not None:
                    params = message.get("params")
                    if message.get("method") == ITEM_COMPLETED and isinstance(params, dict):
                        # item/started repeats this activity; record the completed native copy.
                        if (started := native_subagent_start(params)) is not None:
                            task = asyncio.create_task(record_native_start(started))
                            audit_tasks.add(task)
                            task.add_done_callback(audit_done)
                if savings is not None and message is not None:
                    # Snapshot native billing fields before Auto rewrites models for the TUI.
                    savings.submit("engine", message)
                    params = message.get("params")
                    params = params if isinstance(params, dict) else {}
                    result = message.get("result")
                    result = result if isinstance(result, dict) else {}
                    thread = result.get("thread") or params.get("thread")
                    request = message.get("id")
                    requested = (
                        message.get("method") is None
                        and type(request) in (str, int)
                        and request in native_raw_requests
                    )
                    if requested:
                        native_raw_requests.discard(request)
                    if isinstance(thread, dict) and isinstance(thread.get("id"), str):
                        parent = thread.get("parentThreadId")
                        if requested or (isinstance(parent, str) and parent in native_raw_threads):
                            native_raw_threads.add(thread["id"])
                    if str(message.get("method", "")).startswith("rawResponse/"):
                        # Internal usage subscriptions must not add traffic to the native TUI.
                        thread_id = params.get("threadId")
                        if not isinstance(thread_id, str) or thread_id not in native_raw_threads:
                            continue
                        await tui.send(frame)
                        continue
                if smart_router is not None and message is not None:
                    smart_router.observe(message)
                    if smart_router.handles(message):
                        task = asyncio.create_task(run_router_tool(message))
                        tool_tasks.add(task)
                        task.add_done_callback(tool_done)
                        continue
                if controller is not None and message is not None:
                    controller.observe(message)
                selection = None
                if picker is not None and message is not None:
                    consumed, selection = await picker.observe(message)
                    if consumed:
                        continue
                    frame = json.dumps(message)
                engine_injections = sess.on_engine_frame(frame) if isinstance(frame, str) else []
                for request in sess.take_upstream_requests():
                    # The restore must land before the TUI learns the turn finished,
                    # or a queued follow-up could start on the routed effort.
                    await upstream.send(json.dumps(request))
                if message is not None and message.get("method") == TURN_COMPLETED:
                    # The TUI composes a follow-up from its own settings, so the
                    # restored settings must reach it before the completion does.
                    for injection in engine_injections:
                        await tui.send(json.dumps(injection))
                    engine_injections = []
                await tui.send(frame)
                if selection is not None and picker is not None:
                    task = asyncio.create_task(picker.choose(selection))
                    tool_tasks.add(task)
                    task.add_done_callback(tool_done)
                if message is not None and message.get("method") == "turn/completed":
                    params = message.get("params")
                    turn = params.get("turn") if isinstance(params, dict) else None
                    if (
                        isinstance(params, dict)
                        and isinstance(params.get("threadId"), str)
                        and isinstance(turn, dict)
                        and isinstance(turn.get("id"), str)
                    ):
                        key = (params["threadId"], turn["id"])
                        feedback_input.canceled_turns.discard(key)
                for inj in engine_injections:
                    await tui.send(json.dumps(inj))

        if picker is not None and picker.checking:
            watch = asyncio.create_task(picker.watch_startup())
            tool_tasks.add(watch)
            watch.add_done_callback(tool_done)

        a = asyncio.create_task(tui_to_app())
        b = asyncio.create_task(app_to_tui())
        tasks = {a, b}
        if controller is not None:
            tasks.add(asyncio.create_task(read_tui()))
        try:
            savings = codex_savings.start(session_controls, log)
            if smart_router is not None and savings is not None:
                smart_router.usage_report = savings.usage_report
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tool_tasks:
                task.cancel()
            await asyncio.gather(*tool_tasks, return_exceptions=True)
            if picker is not None:
                upload_tasks = list(picker.upload_tasks)
                for task in upload_tasks:
                    task.cancel()
                await asyncio.gather(*upload_tasks, return_exceptions=True)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # A terminal close must not discard activity already received from Codex.
            await asyncio.gather(*audit_tasks, return_exceptions=True)
            if savings is not None:
                await asyncio.to_thread(savings.stop)
    log("[CONN] TUI session closed")


async def _serve(
    host: str,
    port: int,
    upstream_uri: str,
    model: str | None,
    log,
    switch_message: str | None = None,
    available_models: list[str] | None = None,
    workspace: str | None = None,
    token_provider: TokenProvider | None = None,
    switch_message_fn: SwitchMessageFn | None = None,
    session_controls: Path | None = None,
    provider: str | None = None,
    auto_picker: bool = False,
    validate_model_list: ValidateModelList | None = None,
    startup_verdict: Future[dict] | None = None,
    ws_token: str | None = None,
    bundled_catalog: bool = True,
    launch: CodexLaunch | None = None,
):
    # Browsers send Origin, so refusing it keeps web pages off the port; no token means no access.
    expected = f"Bearer {ws_token}".encode() if ws_token else None

    def authorize(connection, request):
        if request.headers.get("Origin") is not None:
            return connection.respond(403, "Browser requests are not served by Codex.\n")
        supplied = (request.headers.get("Authorization") or "").encode()
        if expected is None or not hmac.compare_digest(supplied, expected):
            return connection.respond(401, "Codex interposer requires its session token.\n")
        return None

    async def handler(tui):
        try:
            await _handle_tui(
                tui,
                upstream_uri,
                model,
                log,
                switch_message,
                available_models,
                workspace,
                token_provider,
                switch_message_fn,
                session_controls,
                provider,
                auto_picker,
                validate_model_list,
                startup_verdict,
                ws_token=ws_token,
                bundled_catalog=bundled_catalog,
                launch=launch,
            )
        except Exception as exc:  # noqa: BLE001
            log(f"[ERR] session: {exc!r}")

    server = await serve(handler, host, port, max_size=None, process_request=authorize)
    bound_port = server.sockets[0].getsockname()[1]
    log(f"[READY] ws://{host}:{bound_port} -> {upstream_uri} (switch -> {model!r})")
    return server


def start_interposer_thread(
    host: str,
    upstream_uri: str,
    model: str | None = None,
    *,
    available_models: list[str] | None = None,
    workspace: str | None = None,
    token_provider: TokenProvider | None = None,
    switch_message_fn: SwitchMessageFn | None = None,
    switch_message: str | None = None,
    log_path: Path | None = None,
    ready_timeout: float = 10.0,
    session_controls: Path | None = None,
    provider: str | None = None,
    auto_picker: bool = False,
    validate_model_list: ValidateModelList | None = None,
    startup_verdict: Future[dict] | None = None,
    ws_token: str | None = None,
    bundled_catalog: bool = True,
    launch: CodexLaunch | None = None,
) -> tuple[int, Callable[[], None]]:
    def log(message: str) -> None:
        if log_path is None:
            return
        line = f"{time.strftime('%H:%M:%S')} {message}\n"
        try:
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError:
            pass

    loop = asyncio.new_event_loop()
    holder: dict = {}
    ready = threading.Event()

    def run() -> None:
        asyncio.set_event_loop(loop)
        try:
            holder["server"] = loop.run_until_complete(
                _serve(
                    host,
                    0,
                    upstream_uri,
                    model,
                    log,
                    switch_message,
                    available_models,
                    workspace,
                    token_provider,
                    switch_message_fn,
                    session_controls,
                    provider,
                    auto_picker,
                    validate_model_list,
                    startup_verdict,
                    ws_token=ws_token,
                    bundled_catalog=bundled_catalog,
                    launch=launch,
                )
            )
            holder["port"] = holder["server"].sockets[0].getsockname()[1]
        except Exception as exc:  # noqa: BLE001
            holder["error"] = exc
            log(f"[ERR] failed to start interposer: {exc!r}")
            ready.set()
            loop.close()
            return
        ready.set()
        loop.run_forever()
        server = holder.get("server")
        if server is not None:
            server.close()
            with contextlib.suppress(Exception):
                loop.run_until_complete(server.wait_closed())
        loop.close()

    thread = threading.Thread(target=run, name="codex-interposer", daemon=True)
    thread.start()

    if not ready.wait(timeout=ready_timeout):
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=ready_timeout)
        raise RuntimeError("Codex interposer did not become ready in time.")
    if error := holder.get("error"):
        raise RuntimeError("Codex interposer failed to start.") from error

    def stop() -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=ready_timeout)

    return holder["port"], stop
