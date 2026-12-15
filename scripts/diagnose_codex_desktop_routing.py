"""Read-only local evidence: installed-tool Python SCRIPT [test file] [exact model filter]."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import shlex
import subprocess
import sys
import time
import tomllib
from datetime import datetime
from pathlib import Path

LIMIT = 4_194_304
MAX_FILES = 100


def attempt(fn):
    try:
        return fn()
    except Exception as exc:
        reasons = {
            "selected native config profile": "selected_native_profile_unsupported",
            "Invalid native model catalog": "invalid_catalog_reference",
            "Cannot read native Codex config": "native_config_unreadable",
            "Cannot read native model catalog": "native_catalog_unreadable",
            "Unsupported Desktop routing record": "routing_record_invalid",
            "Unsupported Desktop catalog restoration record": "catalog_restore_record_invalid",
            "Refusing to replace symlink": "symlink_rejected",
            "installed workspace policy": "workspace_policy_unreadable",
            "wildcard sources are unsupported": "wildcard_policy_unsupported",
        }
        return {
            "error_type": type(exc).__name__,
            "known_reason": next(
                (reason for marker, reason in reasons.items() if marker in str(exc)), None
            ),
        }


def tail_rows(path):
    with path.open("rb") as source:
        size = source.seek(0, os.SEEK_END)
        source.seek(max(0, size - LIMIT))
        if size > LIMIT:
            source.readline()
        data = source.read(LIMIT)
    rows = []
    for line in data.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows, size > LIMIT


def head_meta(path):
    with path.open("rb") as source:
        row = json.loads(source.readline(1_048_577))
    return row.get("payload", {}) if row.get("type") == "session_meta" else {}


def epoch(value):
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return attempt(lambda: datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    return None


def file_time(path):
    return path.stat().st_mtime if path.is_file() else None


def safe_model(value, known):
    return value if isinstance(value, str) and value in known else None


def native_version():
    from ucode.os_compatibility import subprocess_cross_os

    binary = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
    if not binary.is_file():
        return {"binary_exists": False}
    result = subprocess_cross_os.run(
        [str(binary), "--version"],
        capture_output=True,
        text=True,
        timeout=5,
        stdin=subprocess.DEVNULL,
    )
    version = result.stdout.strip()
    return {
        "binary_exists": True,
        "exit_code": result.returncode,
        "version": version if version.startswith("codex-cli ") and len(version) < 100 else None,
    }


def event_evidence(rows, known):
    from ucode.smart_routing.routing import explicit_spawn_model, plaintext_string

    events = []
    calls = {}
    for row in rows:
        body = row.get("payload")
        if not isinstance(body, dict):
            continue
        kind = body.get("type")
        entry = {"at": row.get("timestamp"), "type": kind}
        if row.get("type") == "response_item" and kind in {"function_call", "custom_tool_call"}:
            name = body.get("name")
            if not isinstance(name, str):
                continue
            calls[name] = calls.get(name, 0) + 1
            args = attempt(lambda body=body: json.loads(body.get("arguments", "{}")))
            if not isinstance(args, dict):
                args = {}
            if name == "exec":
                code = body.get("input", "") if kind == "custom_tool_call" else args.get("code", "")
                events.append(
                    {
                        **entry,
                        "name": name,
                        "code_contains_spawn_agent": "spawn_agent" in str(code),
                        "nested_arguments_not_available": True,
                    }
                )
            elif name.endswith("spawn_agent"):
                explicit = explicit_spawn_model(args.get("model"))
                events.append(
                    {
                        **entry,
                        "name": name,
                        "namespace_present": body.get("namespace") is not None,
                        "argument_keys": sorted(args),
                        "explicit_model_present": explicit is not None,
                        "explicit_model": safe_model(explicit, known),
                        "readable_message": plaintext_string(args.get("message")) is not None,
                        "message_present": "message" in args,
                        "encrypted_function_args_present": bool(
                            body.get("encrypted_function_args")
                        ),
                    }
                )
        elif row.get("type") == "event_msg" and kind in {"hook_started", "hook_completed"}:
            run = body.get("run", {})
            if isinstance(run, dict):
                events.append(
                    {
                        **entry,
                        "event_name": run.get("event_name"),
                        "status": run.get("status"),
                        "hooks_file_source": str(run.get("source_path", "")).endswith(
                            "/hooks.json"
                        ),
                        "ug_routing_status_message": run.get("status_message")
                        == "Routing subagent model",
                        "entry_kinds": [
                            item.get("kind")
                            for item in run.get("entries", [])
                            if isinstance(item, dict)
                        ],
                        "failure_signals": [
                            signal
                            for signal in (
                                "ModuleNotFoundError",
                                "ImportError",
                                "SyntaxError",
                                "No such file or directory",
                                "Permission denied",
                                "Smart Router could not route subagent",
                                "router returned HTTP",
                            )
                            if any(
                                signal in str(item.get("text", ""))
                                for item in run.get("entries", [])
                                if isinstance(item, dict)
                            )
                        ],
                    }
                )
        elif row.get("type") == "event_msg" and kind in {
            "collab_agent_spawn_begin",
            "collab_agent_spawn_end",
            "sub_agent_activity",
            "error",
        }:
            events.append(
                {
                    **entry,
                    "model": safe_model(body.get("model"), known),
                    "status": body.get("status"),
                }
            )
    return {"tool_call_counts": calls, "events": events[-20:]}


def user_marker_times(rows, marker):
    matches = []
    for row in rows:
        body = row.get("payload")
        if not isinstance(body, dict):
            continue
        text = []
        if row.get("type") == "event_msg" and body.get("type") == "user_message":
            text = [body.get("message")]
        elif (
            row.get("type") == "response_item"
            and body.get("type") == "message"
            and body.get("role") == "user"
        ):
            content = body.get("content", [])
            if isinstance(content, list):
                text = [
                    item.get("text")
                    for item in content
                    if isinstance(item, dict) and item.get("type") == "input_text"
                ]
        if any(isinstance(value, str) and marker in value for value in text):
            matches.append(row.get("timestamp"))
    return matches


def guard_evidence(desktop, record, state, home, path, metadata, context, native, names):
    payload = {
        "session_id": metadata.get("id"),
        "transcript_path": str(path),
        "model": context.get("model"),
        "cwd": context.get("cwd") or metadata.get("cwd"),
    }
    cwd = payload["cwd"]
    directory = Path(cwd).resolve() if isinstance(cwd, str) and Path(cwd).is_absolute() else None
    created, enabled = epoch(metadata.get("timestamp")), record.get("enabled_since")
    checks = {
        "enabled": record.get("enabled") is True,
        "home_matches": record.get("home") == str(home),
        "workspace_profile_matches": desktop._same_workspace(record, state),
        "owned_hook_present": desktop._owned_hook_present(record) if record else False,
        "candidates_still_allowed": all(model in names for model in record.get("models", [])),
        "desktop_origin": metadata.get("originator") == "Codex Desktop",
        "databricks_provider": metadata.get("model_provider") == "Databricks",
        "v1_or_v2_context": context.get("multi_agent_version") in {"v1", "v2"},
        "native_provider_matches": desktop._provider_matches(home, state),
        "session_after_enable": isinstance(created, (int, float))
        and isinstance(enabled, (int, float))
        and created >= enabled,
        "absolute_cwd": directory is not None,
        "no_project_override": directory is not None
        and not any(
            (ancestor / ".codex" / "config.toml").exists()
            for ancestor in (directory, *directory.parents)
            if ancestor / ".codex" != home
        ),
        "parent_in_native_catalog": context.get("model") in native,
        "native_inventory_unchanged": native == record.get("native_models"),
    }
    actual = desktop.runtime_models(
        payload,
        state,
        host=record.get("workspace"),
        profile=record.get("profile"),
        workspace_id=record.get("workspace_id"),
        models=record.get("models", []),
    )
    return {
        "checks": checks,
        "blocked_checks": [key for key, passed in checks.items() if not passed],
        "installed_runtime_accepts_reconstructed_payload": bool(actual),
        "reconstruction_is_not_proof_of_actual_hook_input": True,
    }


def build_report(test_file, parent_model, state):
    import ucode
    from ucode.agents import codex
    from ucode.agents.desktop import codex_routing as desktop
    from ucode.smart_routing import codex_routing

    home = desktop.hooks_path().parent
    record_result = attempt(desktop._record)
    settings_result = attempt(lambda: desktop._native_config(home))
    native_result = attempt(lambda: desktop.configured_native_models(home))
    record = record_result if "error_type" not in record_result else {}
    settings = settings_result if "error_type" not in settings_result else {}
    native = native_result if isinstance(native_result, list) else []
    known = set(native) | set(record.get("models", []))
    config = settings.get("features", {})
    reference = settings.get("model_catalog_json")
    report = {
        "observed_at": time.time(),
        "authentication_and_routing_not_attempted": True,
        "installed": {
            "version": attempt(lambda: importlib.metadata.version("unity-gateway")),
            "python": sys.executable,
            "package": ucode.__file__,
            "desktop_module": desktop.__file__,
            "desktop_source_sha256": hashlib.sha256(
                Path(desktop.__file__).read_bytes()
            ).hexdigest(),
        },
        "native_app": attempt(native_version),
        "test_file": {"path": str(test_file), "mtime": file_time(test_file)},
        "configuration": {
            "record_read_error": record_result.get("error_type"),
            "record_read_reason": record_result.get("known_reason"),
            "native_config_read_error": settings_result.get("error_type"),
            "native_config_read_reason": settings_result.get("known_reason"),
            "native_catalog_read_error": (
                native_result.get("error_type") if isinstance(native_result, dict) else None
            ),
            "catalog_reference": reference,
            "catalog_is_standard_ug_reference": codex._is_ucode_catalog_reference(reference),
            "compatible_candidate_count": len(
                desktop.native_compatible_models(record.get("models", []), native)
            ),
            "hooks_feature": config.get("hooks") if isinstance(config, dict) else None,
            "native_v2_settings": {
                key: value
                for key, value in config.get("multi_agent_v2", {}).items()
                if key in {"non_code_mode_only", "expose_spawn_agent_model_overrides"}
            }
            if isinstance(config, dict) and isinstance(config.get("multi_agent_v2"), dict)
            else {},
            "enabled": record.get("enabled"),
            "enabled_since": record.get("enabled_since"),
            "record_mtime": file_time(desktop.RECORD_PATH),
            "catalog_restoration_record_present": bool(record.get("catalog_restore")),
            "hooks_file_mtime": file_time(home / "hooks.json"),
            "owned_hook_present": attempt(lambda: desktop._owned_hook_present(record))
            if record
            else False,
            "hook_state": [],
        },
    }
    report["configuration"]["catalog_layers"] = []
    for scope, config_path in (
        ("system", desktop.codex_system_config_path()),
        ("user", home / "config.toml"),
        ("managed", desktop.codex_managed_config_path()),
    ):
        if config_path is None or not config_path.is_file():
            continue
        layer = attempt(
            lambda config_path=config_path: tomllib.loads(
                config_path.read_text(encoding="utf-8-sig")
            )
        )
        report["configuration"]["catalog_layers"].append(
            {
                "scope": scope,
                "catalog_reference": layer.get("model_catalog_json"),
                "read_error": layer.get("error_type"),
            }
        )
    hooks_file = home / "hooks.json"
    hooks = settings.get("hooks", {})
    trust = hooks.get("state", {}) if isinstance(hooks, dict) else {}
    if isinstance(trust, dict):
        report["configuration"]["hook_state"] = [
            {
                "handler": key.removeprefix(str(hooks_file)),
                "enabled": value.get("enabled"),
                "trusted_hash_present": bool(value.get("trusted_hash")),
            }
            for key, value in trust.items()
            if key.startswith(str(hooks_file) + ":pre_tool_use:") and isinstance(value, dict)
        ]
    report["configuration"]["saved_trust_is_not_effective_native_approval"] = True
    commands = record.get("group", {}).get("hooks", [])
    report["configuration"]["hook_interpreters"] = []
    for handler in commands:
        argv = shlex.split(handler.get("command", ""))
        if not argv:
            continue

        def values(flag, argv=argv):
            return [argv[index + 1] for index, arg in enumerate(argv[:-1]) if arg == flag]

        report["configuration"]["hook_interpreters"].append(
            {
                "path": argv[0],
                "exists": Path(argv[0]).is_file(),
                "same_as_diagnostic_python_path": Path(argv[0]).absolute()
                == Path(sys.executable).absolute(),
                "module_entrypoint_matches": argv[1:4] == ["-m", "ucode.cli", "codex-router-hook"],
                "workspace_arg_matches_record": values("--host") == [record.get("workspace")],
                "profile_arg_matches_record": values("--profile") == [record.get("profile")],
                "workspace_id_arg_matches_record": values("--workspace-id")
                == ([record["workspace_id"]] if record.get("workspace_id") else []),
                "models_arg_matches_record": values("--model") == record.get("models"),
                "use_pat_arg_matches_state": ("--use-pat" in argv) == bool(state.get("use_pat")),
            }
        )
    catalog_rows = []
    if isinstance(reference, str):
        report["catalog_mtime"] = file_time(Path(reference))
        catalog = attempt(lambda: json.loads(Path(reference).read_bytes()))
        report["catalog_read_error"] = (
            catalog.get("error_type") if isinstance(catalog, dict) else "not_object"
        )
        if isinstance(catalog, dict) and isinstance(catalog.get("models"), list):
            catalog_rows = [
                {
                    key: model.get(key)
                    for key in (
                        "slug",
                        "multi_agent_version",
                        "tool_mode",
                        "multi_agent_tools_in_code_mode",
                        "visibility",
                    )
                }
                for model in catalog["models"]
                if isinstance(model, dict) and model.get("slug") in known
            ]
    modes = {}
    for model in catalog_rows:
        mode = tuple(
            model.get(key)
            for key in ("multi_agent_version", "tool_mode", "multi_agent_tools_in_code_mode")
        )
        modes.setdefault(mode, []).append(model["slug"])
    report["catalog_candidates_by_mode"] = [
        {
            "multi_agent_version": mode[0],
            "tool_mode": mode[1],
            "multi_agent_tools_in_code_mode": mode[2],
            "models": models,
        }
        for mode, models in modes.items()
    ]
    decisions_path = codex_routing.DECISIONS_PATH
    decisions, limited = tail_rows(decisions_path) if decisions_path.is_file() else ([], False)
    cutoff = report["test_file"]["mtime"]
    decision_rows = [
        {
            "at": row.get("at"),
            "session_id": row.get("session_id"),
            "requested_model": safe_model(row.get("requested_model"), known),
            "before_test_file_mtime": isinstance(row.get("at"), (int, float))
            and cutoff is not None
            and row["at"] < cutoff,
        }
        for row in decisions
    ]
    report["decisions"] = {
        "file_mtime": file_time(decisions_path),
        "tail_truncated": limited,
        "recent": decision_rows[-10:],
        "since_test_file_mtime": [
            row
            for row in decision_rows
            if isinstance(row["at"], (int, float)) and cutoff is not None and row["at"] >= cutoff
        ][-10:],
        "matching_session": [],
        "file_mtime_is_not_proof_of_no_hook_invocation": True,
    }
    paths = sorted(
        (home / "sessions").rglob("*.jsonl"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    selected = None
    parent_tails_read = 0
    headers_read = 0
    skipped_children = 0
    unreadable_files = 0
    truncated_tails = 0
    actual_models = {}
    best_rank = None
    for path in paths[:MAX_FILES]:
        headers_read += 1
        metadata = attempt(lambda path=path: head_meta(path))
        if isinstance(metadata, dict) and "error_type" in metadata:
            unreadable_files += 1
            continue
        if not isinstance(metadata, dict) or metadata.get("originator") != "Codex Desktop":
            continue
        if isinstance(metadata.get("source"), dict) and "subagent" in metadata["source"]:
            skipped_children += 1
            continue
        tail = attempt(lambda path=path: tail_rows(path))
        if isinstance(tail, dict):
            unreadable_files += 1
            continue
        rows, truncated = tail
        parent_tails_read += 1
        truncated_tails += int(truncated)
        contexts = [row["payload"] for row in rows if row.get("type") == "turn_context"]
        context = contexts[-1] if contexts and isinstance(contexts[-1], dict) else {}
        model = context.get("model")
        if isinstance(model, str):
            actual_models[model] = actual_models.get(model, 0) + 1
        if parent_model is not None and model != parent_model:
            continue
        times = user_marker_times(rows, str(test_file))
        epochs = [epoch(value) for value in times]
        dated = [value for value in epochs if isinstance(value, (int, float))]
        after_cutoff = cutoff is not None and any(value >= cutoff for value in dated)
        rank = (
            2 if after_cutoff else int(bool(times)),
            max(dated, default=-1),
            path.stat().st_mtime,
        )
        if best_rank is None or rank > best_rank:
            best_rank = rank
            selected = path, metadata, rows, context, truncated, times, after_cutoff
    report["search"] = {
        "files_total": len(paths),
        "files_examined_limit": MAX_FILES,
        "headers_examined": headers_read,
        "files_outside_scan_limit": max(0, len(paths) - MAX_FILES),
        "bounded_scan_complete": len(paths) <= MAX_FILES and unreadable_files == 0,
        "skipped_child_sessions": skipped_children,
        "unreadable_files": unreadable_files,
        "parent_tail_reads": parent_tails_read,
        "parent_tail_read_limit": MAX_FILES,
        "truncated_parent_tails": truncated_tails,
        "exact_model_filter": parent_model,
        "actual_parent_models": actual_models,
    }
    if selected is None:
        report["session"] = {"found": False}
        return report
    path, metadata, rows, context, truncated, times, after_cutoff = selected
    session_id = metadata.get("id")
    report["session"] = {
        "found": True,
        "path": str(path),
        "id": session_id,
        "created_at": metadata.get("timestamp"),
        "originator": metadata.get("originator"),
        "provider": metadata.get("model_provider"),
        "latest_context_model": context.get("model"),
        "latest_context_version": context.get("multi_agent_version"),
        "latest_context_recorded_at": next(
            (row.get("timestamp") for row in reversed(rows) if row.get("type") == "turn_context"),
            None,
        ),
        "mentions_test_file_in_read_window": any(str(test_file) in json.dumps(row) for row in rows),
        "test_file_in_user_message": bool(times),
        "test_file_user_message_times": times[-5:],
        "user_marker_after_test_file_mtime": after_cutoff,
        "selection_reason": (
            "user_marker_at_or_after_file_mtime"
            if after_cutoff
            else "historical_or_undated_user_marker"
            if times
            else "newest_parent_no_user_marker"
        ),
        "user_marker_is_not_proof_of_completed_inference": True,
        "tail_truncated": truncated,
        **event_evidence(rows, known),
    }
    report["guards_now"] = attempt(
        lambda: guard_evidence(
            desktop,
            record,
            state,
            home,
            path,
            metadata,
            context,
            native,
            desktop._catalog_candidates(state),
        )
    )
    parent = context.get("model")
    canonical = codex_routing.codex_model_id(parent) if isinstance(parent, str) else None
    report["catalog_parent_rows"] = [
        model for model in catalog_rows if model.get("slug") in {parent, canonical}
    ]
    report["decisions"]["matching_session"] = [
        row for row in decision_rows if row["session_id"] == session_id
    ][-10:]
    children = []
    for child_path in paths[:MAX_FILES]:
        child_meta = attempt(lambda child_path=child_path: head_meta(child_path))
        source = child_meta.get("source")
        source = source.get("subagent") if isinstance(source, dict) else None
        source = source.get("thread_spawn") if isinstance(source, dict) else None
        if not isinstance(source, dict) or source.get("parent_thread_id") != session_id:
            continue
        child_rows, _ = tail_rows(child_path)
        child_contexts = [row["payload"] for row in child_rows if row.get("type") == "turn_context"]
        child_context = child_contexts[-1] if child_contexts else {}
        children.append(
            {
                "id": child_meta.get("id"),
                "created_at": child_meta.get("timestamp"),
                "model": safe_model(child_context.get("model"), known),
                "multi_agent_version": child_context.get("multi_agent_version"),
            }
        )
        if len(children) >= 10:
            break
    report["recorded_children"] = children
    return report


if __name__ == "__main__":

    def main():
        test_file = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/ug-desktop-routing-test.txt")
        model = sys.argv[2] if len(sys.argv) > 2 else None
        baseline = {
            "python": sys.executable,
            "unity_gateway_version": attempt(lambda: importlib.metadata.version("unity-gateway")),
        }

        def collect():
            from ucode.state import load_state

            return build_report(test_file, model, load_state())

        return {**baseline, "evidence": attempt(collect)}

    print(json.dumps(attempt(main), indent=2))
