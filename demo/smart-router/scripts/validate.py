#!/usr/bin/env python3
"""Validate the content contract and every unsolved/solved task pair offline."""

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read_manifest(path):
    try:
        import tomllib
    except ImportError:
        print("WARNING: tomllib unavailable; full TOML parsing skipped on Python 3.10.")
        print("         Reading the bundled manifest's literal-only subset instead.")
        return read_literal_manifest(path.read_text(encoding="utf-8"))
    with path.open("rb") as handle:
        return tomllib.load(handle)


def read_literal_manifest(text):
    """Python 3.10 fallback for this manifest, not a general-purpose TOML parser."""
    document = {}
    current = document
    for line_number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line == "[[tasks]]":
            current = {}
            document.setdefault("tasks", []).append(current)
        elif line.startswith("[") and line.endswith("]") and not line.startswith("[["):
            current = document
            for name in line[1:-1].split("."):
                if not re.fullmatch(r"[a-z_]+", name):
                    raise ValueError(f"unsupported table on line {line_number}")
                current = current.setdefault(name, {})
        else:
            key, separator, value = line.partition("=")
            key = key.strip()
            if not separator or not re.fullmatch(r"[a-z_]+", key) or key in current:
                raise ValueError(f"unsupported or duplicate assignment on line {line_number}")
            current[key] = ast.literal_eval(value.strip())
    return document


def check_manifest(manifest):
    if manifest.get("schema_version") != 1:
        raise ValueError("schema_version must be 1")
    if manifest.get("project_dir") != "project":
        raise ValueError("project_dir must be project")
    if not isinstance(manifest.get("project_check"), list) or not manifest["project_check"]:
        raise ValueError("project_check must be a non-empty command array")
    ids = []
    for task in manifest.get("tasks", []):
        task_id = task.get("id", "")
        if not re.fullmatch(r"t[0-9]+-[a-z0-9-]+", task_id):
            raise ValueError(f"invalid task id: {task_id!r}")
        if task.get("size") not in {"S", "M", "L"}:
            raise ValueError(f"invalid size for {task_id}")
        if task.get("kind") not in {"read-only", "fix", "feature"}:
            raise ValueError(f"invalid kind for {task_id}")
        for key in ("timeout_seconds", "max_turns"):
            if type(task.get(key)) is not int or task[key] <= 0:
                raise ValueError(f"{task_id}.{key} must be a positive integer")
        if not isinstance(task.get("estimate_usd"), (int, float)) or task["estimate_usd"] < 0:
            raise ValueError(f"invalid cost estimate for {task_id}")
        for path in (ROOT / "tasks" / task_id / "prompt.md",
                     ROOT / "verifiers" / task_id / "verify.py"):
            if not path.is_file():
                raise ValueError(f"missing {path.relative_to(ROOT)}")
        ids.append(task_id)
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("tasks must be non-empty and have unique IDs")
    defaults = manifest.get("default_tasks")
    if not isinstance(defaults, list) or not set(defaults).issubset(ids):
        raise ValueError("default_tasks must be a subset of tasks")
    return ids


def ignore_caches(directory, names):
    return [name for name in names if name in {".git", "__pycache__"}
            or name.endswith((".pyc", ".pyo"))]


def environment():
    result = {key: value for key, value in os.environ.items()
              if not key.startswith("TINYLEDGER_") and key != "TL_RETRIES"}
    result["PYTHONDONTWRITEBYTECODE"] = "1"
    return result


def run(command, cwd, timeout=120):
    process = subprocess.run(command, cwd=cwd, env=environment(),
                             capture_output=True, text=True, timeout=timeout)
    return process, (process.stdout + process.stderr).strip()


def apply_patch(workdir, patch):
    for arguments in (["--check"], []):
        process, output = run(["git", "apply", *arguments, str(patch)], workdir)
        if process.returncode != 0:
            raise ValueError(f"cannot apply {patch.relative_to(ROOT)}: {output}")


def overlay_solution(workdir, task_id):
    source = ROOT / "solutions" / task_id
    if not source.is_dir():
        raise ValueError(f"missing solutions/{task_id}")
    patch = source / "solution.patch"
    if patch.is_file():
        apply_patch(workdir, patch)
    files = [path for path in source.rglob("*")
             if path.is_file() and path != patch and "__pycache__" not in path.parts
             and not path.name.endswith((".pyc", ".pyo"))]
    if not patch.is_file() and not files:
        raise ValueError(f"empty solution for {task_id}")
    for path in files:
        target = workdir / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def fingerprint(root):
    result = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            result[relative] = ("symlink", os.readlink(path))
        elif path.is_file():
            result[relative] = ("file", path.stat().st_mode,
                                hashlib.sha256(path.read_bytes()).hexdigest())
        elif path.is_dir():
            result[relative] = ("directory",)
    return result


def invoke_verifier(task_id, workdir, original, expected):
    before = fingerprint(workdir), fingerprint(original)
    process, output = run([
        sys.executable, "-I", "-B", str(ROOT / "verifiers" / task_id / "verify.py"),
        "--workdir", str(workdir), "--original", str(original),
    ], ROOT)
    if before != (fingerprint(workdir), fingerprint(original)):
        return False, "verifier modified candidate or original"
    try:
        result = json.loads(process.stdout.strip().splitlines()[-1])
        checks = result["checks"]
        valid = (
            set(result) == {"task", "passed", "checks"}
            and result["task"] == task_id and type(result["passed"]) is bool
            and isinstance(checks, list) and bool(checks)
            and all(set(item) == {"name", "ok", "detail"}
                    and isinstance(item["name"], str) and type(item["ok"]) is bool
                    and isinstance(item["detail"], str) for item in checks)
            and result["passed"] == all(item["ok"] for item in checks)
            and process.returncode == (0 if result["passed"] else 1)
        )
    except (ValueError, IndexError, KeyError, TypeError):
        return False, "invalid verifier result: " + output[-8000:]
    if not valid:
        return False, "verifier violated JSON/exit-code contract: " + output[-8000:]
    if result["passed"] is not expected:
        return False, f"expected passed={expected}: " + output[-16000:]
    failures = [item["name"] for item in checks if not item["ok"]]
    detail = "all checks passed" if expected else "rejected by " + ", ".join(failures)
    return True, detail


def validate_task(task_id):
    with tempfile.TemporaryDirectory(prefix=f"tinyledger-{task_id}-") as folder:
        workdir = Path(folder) / "candidate"
        original = Path(folder) / "original"
        shutil.copytree(ROOT / "project", workdir, ignore=ignore_caches)
        patch = ROOT / "tasks" / task_id / "setup.patch"
        if patch.is_file():
            apply_patch(workdir, patch)
        shutil.copytree(workdir, original)
        unsolved, unsolved_detail = invoke_verifier(task_id, workdir, original, expected=False)
        overlay_solution(workdir, task_id)
        solved, solved_detail = invoke_verifier(task_id, workdir, original, expected=True)
        return unsolved, solved, unsolved_detail, solved_detail


def main():
    rows = []
    details = []
    try:
        manifest = read_manifest(ROOT / "manifest.toml")
        ids = check_manifest(manifest)
        rows.append(("manifest", "PASS", "-", "-"))
    except Exception as exc:
        print(f"FAIL manifest: {type(exc).__name__}: {exc}")
        return 1
    try:
        with tempfile.TemporaryDirectory(prefix="tinyledger-project-") as folder:
            project = Path(folder) / "project"
            shutil.copytree(ROOT / manifest["project_dir"], project, ignore=ignore_caches)
            command = [part.replace("{python}", sys.executable)
                       for part in manifest["project_check"]]
            process, output = run(command, project)
            clean = process.returncode == 0
            rows.append(("clean project", "PASS" if clean else "FAIL", "-", "-"))
            details.append(("clean project", output))
    except Exception as exc:
        rows.append(("clean project", "FAIL", "-", "-"))
        details.append(("clean project", f"{type(exc).__name__}: {exc}"))
    for task_id in ids:
        try:
            unsolved, solved, first, second = validate_task(task_id)
            rows.append((task_id, "PASS" if unsolved and solved else "FAIL",
                         "FAIL (expected)" if unsolved else "MISMATCH",
                         "PASS" if solved else "MISMATCH"))
            details.append((task_id, f"unsolved: {first}\nsolved: {second}"))
        except Exception as exc:
            rows.append((task_id, "FAIL", "ERROR", "ERROR"))
            details.append((task_id, f"{type(exc).__name__}: {exc}"))
    print(f"{'item':<24} {'result':<8} {'unsolved verifier':<20} solved verifier")
    print("-" * 74)
    for name, status, unsolved, solved in rows:
        print(f"{name:<24} {status:<8} {unsolved:<20} {solved}")
    for name, detail in details:
        print(f"\n[{name}]\n{detail}")
    passed = all(row[1] == "PASS" for row in rows)
    print("\nValidation " + ("PASSED" if passed else "FAILED"))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
