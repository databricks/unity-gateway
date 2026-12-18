"""Run paired coding tasks with the installed UG profiles and independent verification."""

from __future__ import annotations

import json
import math
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from ucode.config_io import APP_DIR, atomic_write_json
from ucode.constants import (
    AI_GATEWAY_REQUEST_TAGS_HEADER,
    SMART_ROUTING_CONFIG_KEYS,
    SMART_ROUTING_ENV_KEYS,
)
from ucode.os_compatibility.subprocess_cross_os import popen, run
from ucode.smart_routing.demo.accounting import (
    StreamAccounting,
    activity,
    event_from_line,
    usage_bearing_event,
)
from ucode.smart_routing.demo.capabilities import require_demo_harness
from ucode.smart_routing.demo.content import (
    DemoSource,
    DemoTask,
    Manifest,
    copy_project,
    git,
    inside,
    project_check,
)
from ucode.smart_routing.demo.delegation import CLAUDE_PERMISSION_ARGS, agent_command, combine_usage
from ucode.smart_routing.demo.preflight import PreflightResult, WorkspaceGateway
from ucode.smart_routing.demo.presentation import Dashboard, make_report, render_report
from ucode.smart_routing.demo.routing_evidence import RoutingEvidence
from ucode.smart_routing.pricing import model_key, price_cache_path, write_price_cache

REMOVE_ENV = frozenset(
    (
        *SMART_ROUTING_ENV_KEYS,
        *SMART_ROUTING_CONFIG_KEYS,
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_MODEL",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "AI_GATEWAY_REQUEST_TAGS",
        "UG_HEADERS",
        "UG_CLAUDE_DEFAULT_MODEL",
        "UCODE_CLOUD_HEADLESS_AUTO",
        "ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY",
        "OAUTH_TOKEN",
    )
)
REMOVE_PREFIXES = (
    "SMART_ROUT",
    "ENABLE_SMART_ROUT",
    "ENABLE_SUBAGENT_ROUT",
    "ENABLE_SUBAGENT_MODEL_",
    "UCODE_SESSION_",
    "UCODE_SMART_ROUT",
    "UCODE_ORCHESTRATOR_",
    "UG_CODEX_",
    "UCODE_CLAUDE_",
    "CLAUDE_CODE_",
    "CLAUDE_AGENT_",
    "ANTHROPIC_DEFAULT_",
    "CODEX_THREAD_",
    "CODEX_PARENT_",
    "ISAAC_",
    "GIT_",
)


def child_environment(
    parent: Mapping[str, str], run_id: str, arm: str, task: str, *, tag_requests: bool = True
) -> dict[str, str]:
    env = {
        key: value
        for key, value in parent.items()
        if key not in REMOVE_ENV
        and not key.startswith(REMOVE_PREFIXES)
        and (not key.startswith("CODEX_") or key == "CODEX_HOME")
    }
    if tag_requests:
        # AI_GATEWAY_REQUEST_TAGS is rendered into shared agent files. UG_HEADERS is consumed
        # only by Claude's installed header mod or Codex's per-launch config layer.
        tags = json.dumps({"demo_run": run_id, "demo_arm": arm, "demo_task": task})
        env["UG_HEADERS"] = f"{AI_GATEWAY_REQUEST_TAGS_HEADER}: {tags}"
    # Make the interpreter named in the task's instructions the same one used by its verifier.
    env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), env.get("PATH", "")])
    return env


def launch_argv(harness: str, arm: str, task: DemoTask, model: str | None = None) -> list[str]:
    require_demo_harness(harness)
    argv = [
        sys.executable,
        "-m",
        "ucode.entrypoint",
        harness,
        "--enable-smart-routing" if arm == "on" else "--disable-smart-routing",
    ]
    if model:
        argv += ["--model", model]
    argv += ["--"]
    if harness == "claude":
        return [
            *argv,
            "-p",
            "--verbose",
            "--output-format",
            "stream-json",
            "--include-partial-messages",
            *CLAUDE_PERMISSION_ARGS,
            "--max-turns",
            str(task.max_turns),
        ]
    raise ValueError(f"Unsupported harness: {harness}")


def stop_process_tree(proc: Any) -> None:
    if os.name == "nt":
        if proc.poll() is not None:
            return
        from ucode.os_compatibility.system_cross_os import windows_system32_dir

        run(
            [str(windows_system32_dir() / "taskkill.exe"), "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
            timeout=15,
        )
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        return

    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        proc.wait(timeout=3)
        return
    except PermissionError:
        # macOS can return EPERM for an exited, unreaped group leader. Reap it
        # before checking for descendants, but surface errors for a live child.
        if proc.poll() is None:
            raise
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    # The leader may have exited before a tool grandchild. Escalate only for a live group.
    try:
        os.killpg(proc.pid, 0)
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=10)


def prepare_workdir(source: DemoSource, manifest: Manifest, task: DemoTask, target: Path) -> None:
    copy_project(inside(source.root, manifest.project_dir), target)
    git(target, "init", "--quiet")
    patch = inside(source.root, f"tasks/{task.id}/setup.patch")
    if patch.is_file():
        git(target, "apply", "--check", str(patch))
        git(target, "apply", str(patch))
    git(target, "add", "--all")
    git(
        target,
        "-c",
        "user.name=Demo",
        "-c",
        "user.email=demo@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "--allow-empty",
        "-m",
        "Demo baseline\n\nCo-authored-by: Isaac <no-reply@databricks.com>",
    )


def verify(
    source: DemoSource,
    task: DemoTask,
    workdir: Path,
    original: Path,
    env: dict[str, str],
    *,
    timeout: float = 120,
) -> dict:
    verifier = inside(source.root, f"verifiers/{task.id}/verify.py")
    try:
        argv = [
            sys.executable,
            "-I",
            str(verifier),
            "--workdir",
            str(workdir),
            "--original",
            str(original),
        ]
        proc = popen(
            argv,
            cwd=source.root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if os.name == "nt"
            else 0,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        finally:
            # A completed verifier can still leave candidate descendants in its group.
            stop_process_tree(proc)
        (workdir.parent / "verify.log").write_text(stdout + stderr, encoding="utf-8")
        last = stdout.strip().splitlines()
        result = json.loads(last[-1]) if last else {}
        checks = result.get("checks") if isinstance(result, dict) else None
        valid = (
            isinstance(result, dict)
            and result.get("task") == task.id
            and type(result.get("passed")) is bool
            and isinstance(checks, list)
            and bool(checks)
            and all(
                isinstance(c, dict)
                and isinstance(c.get("name"), str)
                and type(c.get("ok")) is bool
                and isinstance(c.get("detail"), str)
                for c in checks
            )
        )
        if not valid or proc.returncode not in (0, 1):
            raise ValueError("Verifier did not return the manifest's JSON result contract.")
        if result["passed"] != (proc.returncode == 0) or result["passed"] != all(
            c["ok"] for c in checks
        ):
            raise ValueError("Verifier exit status, passed field and checks disagree.")
        return result
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {
            "task": task.id,
            "passed": False,
            "checks": [{"name": "verifier", "ok": False, "detail": str(exc)}],
        }


def prepare_run_projects(
    directory: Path,
    source: DemoSource,
    manifest: Manifest,
    tasks: list[DemoTask],
    *,
    check_project: bool = True,
) -> tuple[Path, ...]:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = directory / "prepared.json"
    task_ids = [task.id for task in tasks]
    if marker.is_file():
        existing = json.loads(marker.read_text(encoding="utf-8"))
        if existing.get("tasks") != task_ids:
            raise ValueError("Run directory was prepared for a different task selection.")
        if check_project and not existing.get("project_checked"):
            project_check(manifest, directory / "pristine")
            atomic_write_json(marker, {"tasks": task_ids, "project_checked": True})
    else:
        pristine = directory / "pristine"
        copy_project(inside(source.root, manifest.project_dir), pristine)
        if check_project:
            project_check(manifest, pristine)
        for task in tasks:
            original = directory / "original" / task.id
            prepare_workdir(source, manifest, task, original)
            for arm in ("off", "on"):
                workdir = directory / "arms" / arm / task.id / "workdir"
                copy_project(original, workdir)
                git(workdir, "init", "--quiet")
                git(workdir, "add", "--all")
                git(
                    workdir,
                    "-c",
                    "user.name=Demo",
                    "-c",
                    "user.email=demo@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "--quiet",
                    "--allow-empty",
                    "-m",
                    "Demo baseline\n\nCo-authored-by: Isaac <no-reply@databricks.com>",
                )
        atomic_write_json(marker, {"tasks": task_ids, "project_checked": check_project})
    return tuple(
        directory / "arms" / arm / task.id / "workdir" for task in tasks for arm in ("off", "on")
    )


class SessionStopped(RuntimeError):
    pass


class DemoRunner:
    def __init__(
        self,
        directory: Path,
        source: DemoSource,
        manifest: Manifest,
        tasks: list[DemoTask],
        preflight: PreflightResult,
        *,
        harness: str = "claude",
        model: str | None = None,
        concurrency: int = 3,
        max_cost_per_arm: float = 5,
        gateway: WorkspaceGateway | None = None,
        open_browser: bool = False,
        launcher: Callable[..., Any] = popen,
        machine: bool = False,
    ) -> None:
        self.directory, self.source, self.manifest, self.tasks = directory, source, manifest, tasks
        self.preflight, self.harness = preflight, harness
        self.gateway = gateway
        self.open_browser = open_browser
        # Pin the resolved native default identically so the arms share one main baseline.
        self.model = model or preflight.main_models.get(harness)
        self.concurrency, self.max_cost_per_arm, self.launcher = (
            concurrency,
            max_cost_per_arm,
            launcher,
        )
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.startup_lock = threading.Lock()
        self.route_lock = threading.Lock()
        self.arm_stops: dict[str, str] = {}
        self.usage: dict[tuple[str, str], dict] = {}
        self.semaphores = {arm: threading.Semaphore(concurrency) for arm in ("off", "on")}
        self.dashboard = Dashboard(directory.name, [t.id for t in tasks], machine=machine)

    def _stopped(self, arm: str) -> str | None:
        with self.lock:
            return "interrupted" if self.cancelled.is_set() else self.arm_stops.get(arm)

    def _consume(self, accounting: StreamAccounting, arm: str, task: str, event: dict) -> dict:
        accounting.add(event)
        if not usage_bearing_event(event):
            return self.usage.get((arm, task), {"tokens": 0, "known_cost_usd": 0.0, "unpriced": []})
        summary = accounting.summary()
        with self.lock:
            self.usage[arm, task] = summary
            cost = sum(v["known_cost_usd"] for (a, _), v in self.usage.items() if a == arm)
            if cost >= self.max_cost_per_arm:
                self.arm_stops[arm] = "cost_cap"
            if summary["unpriced"]:
                # Continuing with unpriced usage would make the observed-cost cap meaningless.
                self.arm_stops[arm] = "unpriced_usage"
                if self.manifest.controlled_delegation:
                    self.arm_stops.setdefault("on" if arm == "off" else "off", "comparison_stopped")
        return summary

    def _decisions(
        self, session_id: str | None, directory: Path, evidence: RoutingEvidence
    ) -> str | None:
        from ucode.smart_routing.session_log import session_log_path

        path = session_log_path(self.harness, session_id)
        evidence.refresh_controls()
        if path is None or not path.is_file():
            return evidence.disabled_reason
        text = path.read_text(encoding="utf-8")
        (directory / "routing.jsonl").write_text(text, encoding="utf-8")
        decisions = [event_from_line(line) for line in text.splitlines()]
        evidence.observe_records(decisions)
        decisions = [
            row
            for row in decisions
            if row.get("session_id") == session_id
            and isinstance(row.get("at"), int | float)
            and row["at"] >= evidence.started_at
        ]
        if any(row.get("routing_disabled") is True for row in decisions):
            return "Routing disabled by launch-time validation."
        rows = [row for row in decisions if row.get("type") == "decision"]
        if rows:
            row = rows[-1]
            return f"Routing → {row.get('selected_model')}: {row.get('rationale', '')}"[:240]
        return None

    def _session(self, arm: str, task: DemoTask) -> dict:
        if not self.manifest.controlled_delegation:
            return self._stage(arm, task)
        with self.semaphores[arm]:
            return self._ticket(arm, task)

    def _select_worker(self, task: DemoTask, ticket: str, deadline: float):
        assert self.gateway
        # Serialize only the short classifier calls. A rejection pauses the
        # shared queue so other tickets cannot immediately exhaust it again.
        with self.route_lock:
            for delay in (2, 5, 10, 20, 0):
                if self._stopped("on") or time.time() >= deadline:
                    raise RuntimeError("Routing stopped before selection.")
                try:
                    return self.gateway.select_worker(
                        self.harness, ticket, self.preflight.pools[self.harness]
                    )
                except RuntimeError as exc:
                    if not (
                        str(exc).startswith("router returned HTTP 429")
                        and delay
                        and time.time() + delay < deadline
                    ):
                        raise
                    self.dashboard.update(
                        "on", task.id, activity=f"Router busy · retry in {delay}s", status="routing"
                    )
                    self.cancelled.wait(delay)
        raise RuntimeError("Router unavailable.")

    def _ticket(self, arm: str, task: DemoTask) -> dict:
        assert self.gateway and self.model
        directory = self.directory / "arms" / arm / task.id
        start = time.time()
        ticket = inside(self.source.root, f"tasks/{task.id}/prompt.md").read_text(encoding="utf-8")
        worker = self.model
        routing: dict = {"state": "off", "enabled_proven": False, "decision_count": 0}
        if arm == "on" and not self._stopped(arm):
            self.dashboard.update(arm, task.id, status="routing", activity="Selecting worker")
            try:
                choice = self._select_worker(task, ticket, start + task.timeout_seconds)
                worker = choice.model
                routing = {
                    "state": "selected",
                    "enabled_proven": False,
                    "decision_count": 1,
                    "selected_model": worker,
                    "rationale": choice.rationale,
                }
                (directory / "routing.jsonl").write_text(
                    json.dumps({"type": "decision", **routing}) + "\n", encoding="utf-8"
                )
            except (RuntimeError, ValueError, OSError) as exc:
                with self.lock:
                    self.arm_stops.setdefault(arm, "routing_failed")
                    self.arm_stops.setdefault("off", "comparison_stopped")
                routing.update(state="failed", reason=str(exc))
        # An interrupted or rejected route has no selected worker.
        selected = worker if arm == "off" else routing.get("selected_model", "")
        self.dashboard.update(
            arm,
            task.id,
            worker=selected,
            reason=routing.get("rationale", ""),
            activity="Starting worker",
        )
        result = self._stage(arm, task, worker=worker, deadline=start + task.timeout_seconds)
        result.update(
            worker=selected,
            main_model=self.model,
            routing=routing,
            started_at=start,
            title=task.title,
            size=task.size,
        )
        if routing.get("reason"):
            result["error"] = routing["reason"]
        stages = [result["accounting"]]
        if arm == "on" and routing["decision_count"]:
            routing["enabled_proven"] = (
                set(stages[0]["models"]) == {model_key(worker)} and result["status"] == "completed"
            )
            if not routing["enabled_proven"]:
                routing["reason"] = (
                    "Could not confirm the routed worker completed on the selected model."
                )
        if result["status"] == "completed":
            self.dashboard.update(arm, task.id, activity="Reviewing changes", phase="review")
            review = self._stage(
                arm, task, worker=self.model, review=True, deadline=start + task.timeout_seconds
            )
            stages.append(review["accounting"])
            result.update(
                status=review["status"],
                exit_code=review["exit_code"],
                finished_at=review["finished_at"],
                accounting=combine_usage(*stages),
            )
            if review.get("error"):
                result["error"] = review["error"]
        result["stages"] = stages
        result["elapsed_seconds"] = (result["finished_at"] or time.time()) - start
        self.dashboard.update(
            arm,
            task.id,
            status=result["status"],
            tokens=result["accounting"]["tokens"],
            known_cost_usd=result["accounting"]["known_cost_usd"],
        )
        atomic_write_json(directory / "session.json", result)
        return result

    def _stage(
        self,
        arm: str,
        task: DemoTask,
        *,
        worker: str | None = None,
        review: bool = False,
        deadline: float | None = None,
    ) -> dict:
        accounting = StreamAccounting(
            self.preflight.prices,
            self.harness,
            worker or self.preflight.main_models.get(self.harness),
            pinned_worker=worker is not None,
            response_aliases=self.manifest.response_aliases,
        )
        result = {
            "arm": arm,
            "task": task.id,
            "status": "queued",
            "started_at": None,
            "finished_at": None,
            "elapsed_seconds": 0.0,
            "exit_code": None,
            "passed": False,
        }
        directory = self.directory / "arms" / arm / task.id
        directory.mkdir(parents=True, exist_ok=True)
        proc = None
        startup_locked = False
        evidence = RoutingEvidence(directory / "workdir", time.time())
        with nullcontext() if worker else self.semaphores[arm]:
            reason = self._stopped(arm)
            if reason:
                result["status"] = reason
            else:
                result.update(status="running", started_at=time.time())
                self.dashboard.update(arm, task.id, status="running")
                started = time.monotonic()
                try:
                    # ug rewrites shared native config files before handing off. They are not
                    # atomic read-modify-write operations; native init proves that phase is past.
                    while not worker and not self.startup_lock.acquire(timeout=0.1):
                        if reason := self._stopped(arm):
                            raise SessionStopped(reason)
                    startup_locked = not worker
                    if reason := self._stopped(arm):
                        raise SessionStopped(reason)
                    started = time.monotonic()
                    result["started_at"] = time.time()
                    evidence.started_at = result["started_at"]
                    argv = (
                        agent_command(self.harness, worker, task, review=review)
                        if worker
                        else launch_argv(self.harness, arm, task, self.model)
                    )
                    atomic_write_json(
                        directory / ("review.json" if review else "launch.json"), {"argv": argv}
                    )
                    env = child_environment(
                        os.environ,
                        self.directory.name,
                        arm,
                        task.id,
                        tag_requests=self.preflight.request_tagging.get(self.harness, False),
                    )
                    prompt = inside(self.source.root, f"tasks/{task.id}/prompt.md").read_text(
                        encoding="utf-8"
                    )
                    if not worker:
                        prompt += f"\n\nThe project Python interpreter is {sys.executable}. Work only in the current project."
                    else:
                        prompt += """
Use python from PATH. Work only in this project. No network, subagents or commits. Keep output concise."""
                        if review:
                            prompt = (
                                """You are the lead developer reviewing a worker's completed ticket. Check the work in this directory against the ticket below. Inspect only the relevant changes, including any new files. Correct concrete defects if necessary. Avoid unrelated work. Respond with a one-sentence finding. The evaluation runs independently afterwards.

"""
                                + prompt
                            )
                        else:
                            prompt = "Complete this delegated coding ticket.\n\n" + prompt
                    proc = self.launcher(
                        argv,
                        cwd=directory / "workdir",
                        env=env,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        start_new_session=os.name != "nt",
                    )
                    lines: queue.Queue[str | None] = queue.Queue()

                    def read_stream() -> None:
                        try:
                            with (directory / "stream.jsonl").open(
                                "a" if review else "w", encoding="utf-8"
                            ) as output:
                                for line in proc.stdout:
                                    output.write(line)
                                    output.flush()
                                    lines.put(line)
                        finally:
                            lines.put(None)

                    reader = threading.Thread(target=read_stream, daemon=True)
                    reader.start()
                    try:
                        proc.stdin.write(prompt)
                        proc.stdin.close()
                    except BrokenPipeError:
                        pass
                    ended = False
                    decision_activity = None
                    last_evidence_read = 0.0
                    while not ended or proc.poll() is None:
                        reason = self._stopped(arm)
                        if (
                            reason
                            or time.monotonic() - started >= task.timeout_seconds
                            or (deadline is not None and time.time() >= deadline)
                        ):
                            result["status"] = reason or "timeout"
                            break
                        try:
                            line = lines.get(timeout=0.1)
                        except queue.Empty:
                            line = ""
                        if line is None:
                            ended = True
                        elif line:
                            event = event_from_line(line)
                            if not worker and arm == "on":
                                evidence.observe_init(event)
                            initialized = (
                                (event.get("type") == "system" and event.get("subtype") == "init")
                                if self.harness == "claude"
                                else event.get("type") == "thread.started"
                            )
                            if startup_locked and initialized:
                                result["startup_completed_at"] = time.time()
                                self.startup_lock.release()
                                startup_locked = False
                            summary = self._consume(
                                accounting, arm, task.id + ("/review" if review else ""), event
                            )
                            prior = self.usage.get((arm, task.id), {}) if review else {}
                            update = {
                                "tokens": summary["tokens"] + prior.get("tokens", 0),
                                "known_cost_usd": summary["known_cost_usd"]
                                + prior.get("known_cost_usd", 0),
                            }
                            current = activity(event)
                            if current:
                                update["activity"] = current
                            if current or usage_bearing_event(event):
                                self.dashboard.update(arm, task.id, **update)
                        if (
                            not worker
                            and arm == "on"
                            and time.monotonic() - last_evidence_read >= 0.25
                        ):
                            last_evidence_read = time.monotonic()
                            current_decision = self._decisions(
                                accounting.session_id, directory, evidence
                            )
                            if current_decision and current_decision != decision_activity:
                                decision_activity = current_decision
                                self.dashboard.update(arm, task.id, activity=current_decision)
                    stop_process_tree(proc)
                    reader.join(timeout=10)
                    if reader.is_alive():
                        accounting.warnings.add(
                            "Stream reader did not close after process termination."
                        )
                    while not lines.empty():
                        line = lines.get_nowait()
                        if line:
                            event = event_from_line(line)
                            if not worker and arm == "on":
                                evidence.observe_init(event)
                            self._consume(
                                accounting, arm, task.id + ("/review" if review else ""), event
                            )
                    result["exit_code"] = proc.returncode
                    if result["status"] == "running" and self._stopped(arm):
                        result["status"] = self._stopped(arm)
                    if result["status"] == "running":
                        result["status"] = (
                            "completed"
                            if proc.returncode == 0
                            and accounting.completed
                            and accounting.succeeded
                            else "agent_failed"
                        )
                    if not worker and arm == "on":
                        decision_activity = self._decisions(
                            accounting.session_id, directory, evidence
                        )
                        if decision_activity == "Routing disabled by launch-time validation.":
                            result["status"] = "routing_disabled"
                except SessionStopped as exc:
                    result["status"] = str(exc)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    result.update(status="error", error=str(exc))
                finally:
                    if startup_locked:
                        self.startup_lock.release()
                        startup_locked = False
                    if proc is not None and proc.poll() is None:
                        stop_process_tree(proc)
                    result.update(
                        elapsed_seconds=time.monotonic() - started, finished_at=time.time()
                    )
        result["accounting"] = accounting.summary()
        if worker:
            if result["status"] == "completed" and set(result["accounting"]["models"]) != {
                model_key(worker)
            }:
                result.update(
                    status="model_mismatch",
                    error=f"Expected {worker}, observed {list(result['accounting']['models'])}",
                )
            return result
        if not worker and arm == "on":
            result["routing"] = evidence.document(spawn_count=accounting.spawn_count)
            if (
                not result["routing"]["enabled_proven"]
                and accounting.spawn_count > 0
                and result["status"] == "completed"
            ):
                result["status"] = (
                    "routing_disabled"
                    if result["routing"]["state"] == "disabled"
                    else "routing_not_proven"
                )
        else:
            result["routing"] = {"state": "off", "enabled_proven": False, "decision_count": 0}
        self.dashboard.update(
            arm,
            task.id,
            status=result["status"],
            tokens=result["accounting"]["tokens"],
            known_cost_usd=result["accounting"]["known_cost_usd"],
        )
        atomic_write_json(directory / "session.json", result)
        return result

    def _savings_crosscheck(self, result: dict, workspace: str) -> None:
        from ucode.smart_routing import savings
        from ucode.smart_routing.demo.content import SAFE_ID

        identifier = result["accounting"].get("session_id")
        if result["arm"] != "on" or not identifier or not SAFE_ID.fullmatch(identifier):
            return
        path = (
            savings.usage_directory(APP_DIR, workspace, agent=self.harness) / f"{identifier}.json"
        )
        if not path.is_file():
            result["savings_crosscheck"] = {"available": False}
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            summary = savings.usage_summary(
                raw, price_cache=price_cache_path(self.directory, workspace)
            )
            usage = summary.get("usage")
            snapshot_cost = usage.get("actual") if isinstance(usage, dict) else None
            captured = result["accounting"]["cost_usd"]
            result["savings_crosscheck"] = {
                "available": snapshot_cost is not None,
                "snapshot_cost_usd": snapshot_cost,
                "matches": abs(float(snapshot_cost) - captured) < 0.000001
                if snapshot_cost is not None and captured is not None
                else None,
            }
            if result["savings_crosscheck"]["matches"] is False:
                result["accounting"]["partial"] = True
                result["accounting"]["cost_usd"] = None
                result["accounting"]["warnings"].append(
                    "Captured cost disagrees with the independently recorded savings snapshot."
                )
        except (OSError, ValueError, TypeError) as exc:
            result["savings_crosscheck"] = {"available": False, "reason": str(exc)}

    def run(self) -> dict:
        if not self.manifest.controlled_delegation:
            require_demo_harness(self.harness)
        elif (
            not self.gateway
            or not self.model
            or self.model not in self.preflight.pools.get(self.harness, [])
        ):
            raise ValueError("Missing validated demo pool.")
        if self.preflight.blocked:
            raise ValueError("Preflight failed; no agent sessions launched.")
        if (
            not self.tasks
            or self.concurrency < 1
            or not math.isfinite(self.max_cost_per_arm)
            or self.max_cost_per_arm <= 0
        ):
            raise ValueError("Concurrency and cost limit must be positive.")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write_json(self.directory / "preflight.json", self.preflight.document())
        prepare_run_projects(self.directory, self.source, self.manifest, self.tasks)
        workspace = next(
            (
                row["detail"]
                for row in self.preflight.checks
                if row["check"] == "workspace/auth" and row["ok"]
            ),
            "",
        )
        if workspace:
            write_price_cache(price_cache_path(self.directory, workspace), self.preflight.prices)
        run_info = {
            "run_id": self.directory.name,
            "harness": self.harness,
            "tasks": [task.id for task in self.tasks],
        }
        status_path = self.directory / "run.json"
        atomic_write_json(status_path, {**run_info, "status": "running"})
        try:
            results = self._run_sessions()
        except Exception as exc:
            atomic_write_json(status_path, {**run_info, "status": "failed"})
            if self.manifest.controlled_delegation:
                from ucode.smart_routing.demo.report import failed_html, write_view

                try:
                    write_view(self.directory / "report.html", failed_html())
                except OSError as error:
                    print(f"Could not update HTML report: {error}", file=sys.stderr)
            raise RuntimeError(
                f"Demo session failed. Remaining work cancelled. Check logs in {self.directory}."
            ) from exc

        # No verifier bytes are checked out until every arm's process tree has stopped.
        verifier_error = None
        try:
            if self.cancelled.is_set():
                verifier_error = "Verification not run after interruption."
            else:
                self.source.fetch_verifiers()
        except KeyboardInterrupt:
            self.cancelled.set()
            verifier_error = "Verifier fetch interrupted."
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            verifier_error = str(exc)
        tasks = {task.id: task for task in self.tasks}
        for result in results:
            directory = self.directory / "arms" / result["arm"] / result["task"]
            if verifier_error:
                verification = {
                    "task": result["task"],
                    "passed": False,
                    "checks": [{"name": "verifier fetch", "ok": False, "detail": verifier_error}],
                }
            else:
                try:
                    verification = verify(
                        self.source,
                        tasks[result["task"]],
                        directory / "workdir",
                        self.directory / "original" / result["task"],
                        child_environment(
                            os.environ, self.directory.name, result["arm"], result["task"]
                        ),
                    )
                except KeyboardInterrupt:
                    self.cancelled.set()
                    verifier_error = "Verification interrupted."
                    verification = {
                        "task": result["task"],
                        "passed": False,
                        "checks": [
                            {
                                "name": "verification interrupted",
                                "ok": False,
                                "detail": verifier_error,
                            }
                        ],
                    }
            atomic_write_json(directory / "verify.json", verification)
            result["verification"] = verification
            result["passed"] = verification["passed"] and result["status"] == "completed"
            if not self.manifest.controlled_delegation:
                self._savings_crosscheck(result, workspace)
        report = make_report(
            self.directory.name,
            self.harness,
            results,
            self.preflight.document(),
            {
                "name": self.manifest.name,
                "controlled_delegation": self.manifest.controlled_delegation,
                "commit": self.source.commit,
                "ref": self.source.ref,
                "development": self.source.development,
            },
        )
        atomic_write_json(self.directory / "report.json", report)
        if self.manifest.controlled_delegation:
            from ucode.smart_routing.demo.report import report_html, write_view

            try:
                write_view(self.directory / "report.html", report_html(report))
            except (RuntimeError, OSError) as exc:
                print(f"Could not save HTML report: {exc}", file=sys.stderr)
        (self.directory / "report.md").write_text(render_report(report), encoding="utf-8")
        atomic_write_json(status_path, {**run_info, "status": "finished"})
        return report

    def _run_sessions(self) -> list[dict]:
        if self.manifest.controlled_delegation:
            self.dashboard.present(
                self.directory / "report.html",
                self.harness,
                self.model or "",
                {t.id: t.title for t in self.tasks},
                project=self.manifest.name,
                launch=self.open_browser,
            )
        with (
            self.dashboard,
            ThreadPoolExecutor(max_workers=self.concurrency) as off_pool,
            ThreadPoolExecutor(max_workers=self.concurrency) as on_pool,
        ):
            futures = []
            try:
                for task in self.tasks:
                    for arm, pool in (("off", off_pool), ("on", on_pool)):
                        futures.append(pool.submit(self._session, arm, task))
                for future in as_completed(futures):
                    future.result()
            except KeyboardInterrupt:
                # Workers observe cancellation even for a silent child and return partial rows.
                self.cancelled.set()
            except BaseException:
                self.cancelled.set()
                for future in futures:
                    future.cancel()
                raise
        return [future.result() for future in futures]
