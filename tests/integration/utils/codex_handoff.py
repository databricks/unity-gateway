"""Read-only evidence for the pinned app's executable selection and child processes."""

import mmap
import re
import shlex
import stat
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path, PureWindowsPath

_EXECUTABLE_ENV = re.compile(rb"CODEX_[A-Z_]*(?:CLI|APP_SERVER)[A-Z_]*(?:PATH|EXECUTABLE)")
_WINDOWS_RUNTIME_ANCHORS = ("CODEX_WINDOWS_REGISTERED_CORE", "codexWindowsAppContainedCore")
_WINDOWS_RUNTIME_MODULES = (29805, 8892)
_MANIFEST_BYTE_LIMIT = 256 * 1024
_MANIFEST_APPLICATION_LIMIT = 16
_MANIFEST_PATH_LIMIT = 4096


def bundled_executable_selection(
    bundle: Path,
    *,
    resources: Path | None = None,
    semantic_anchors: tuple[str, ...] = (),
    module_definitions: tuple[int, ...] = (),
) -> dict:
    resources = (bundle / "Contents/Resources" if resources is None else resources).resolve()
    if not resources.is_relative_to(bundle.resolve()):
        return {"sources": [], "resource_outside_bundle": True, "source_limit_reached": False}
    candidates = sorted(resources.glob("*.asar"))
    candidates.extend(sorted(resources.glob("*.js")))
    app = resources / "app"
    if app.is_dir() and app.resolve().is_relative_to(resources):
        candidates.extend(sorted(app.rglob("*.js"))[:16])
    sources = []
    for path in candidates[:16]:
        if not path.is_file() or not path.resolve().is_relative_to(resources):
            continue
        size = path.stat().st_size
        limit = min(size, 256 * 1024 * 1024)
        matches = []
        semantic_seen = set()
        semantic_omitted = False
        module_seen = set()
        module_omitted = False
        if size:
            with (
                path.open("rb") as stream,
                mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data,
            ):
                counts = {}
                for match in _EXECUTABLE_ENV.finditer(data, 0, limit):
                    name = match.group().decode("ascii")
                    counts[name] = counts.get(name, 0) + 1
                    if counts[name] > 4:
                        continue
                    context_after = 32 * 1024 if name == "CODEX_APP_RUNTIME_CLI_PATH" else 768
                    start = max(0, match.start() - 384)
                    end = min(limit, match.end() + context_after)
                    context = data[start:end].decode("utf-8", errors="replace")
                    matches.append({"variable": name, "offset": match.start(), "context": context})
                    if len(matches) == 16:
                        break
                if module_definitions:
                    identifiers = b"|".join(
                        re.escape(str(module).encode("ascii")) for module in module_definitions
                    )
                    argument = rb"[A-Za-z_$][A-Za-z0-9_$]{0,63}"
                    pattern = re.compile(
                        rb"(?<=[{},])(?P<module>"
                        + identifiers
                        + rb")\((?:"
                        + argument
                        + rb"(?:,"
                        + argument
                        + rb"){0,2})?\)\{"
                    )
                    counts = {}
                    for match in pattern.finditer(data, 0, limit):
                        module = int(match.group("module"))
                        module_seen.add(module)
                        if len(matches) == 16:
                            module_omitted = True
                            break
                        counts[module] = counts.get(module, 0) + 1
                        if counts[module] > 4:
                            module_omitted = True
                            continue
                        start = match.start("module")
                        end = min(limit, match.end() + 32 * 1024)
                        matches.append(
                            {
                                "variable": f"module:{module}",
                                "module_id": module,
                                "offset": start,
                                "definition_signature": data[start : match.end()].decode("ascii"),
                                "context": data[start:end].decode("utf-8", errors="replace"),
                                "reference_kind": "public_module_observation",
                                "context_truncated": end < size,
                                "definitions_resolved": False,
                            }
                        )
                if semantic_anchors:
                    pattern = re.compile(
                        b"|".join(re.escape(name.encode("ascii")) for name in semantic_anchors)
                    )
                    counts = {}
                    for match in pattern.finditer(data, 0, limit):
                        name = match.group().decode("ascii")
                        semantic_seen.add(name)
                        if len(matches) == 16:
                            semantic_omitted = True
                            break
                        counts[name] = counts.get(name, 0) + 1
                        if counts[name] > 4:
                            semantic_omitted = True
                            continue
                        start = max(0, match.start() - 16 * 1024)
                        end = min(limit, match.end() + 16 * 1024)
                        matches.append(
                            {
                                "variable": name,
                                "offset": match.start(),
                                "context": data[start:end].decode("utf-8", errors="replace"),
                                "reference_kind": "semantic",
                                "context_truncated": start > 0 or end < size,
                                "definitions_resolved": False,
                            }
                        )
        sources.append(
            {
                "path": path.relative_to(resources).as_posix(),
                "bytes_scanned": limit,
                "truncated": size > limit or len(matches) == 16,
                "references": matches,
                **(
                    {
                        "module_definitions_seen": sorted(module_seen),
                        "module_definitions_omitted": module_omitted,
                    }
                    if module_definitions
                    else {}
                ),
                **(
                    {
                        "semantic_anchors_seen": sorted(semantic_seen),
                        "semantic_references_omitted": semantic_omitted,
                    }
                    if semantic_anchors
                    else {}
                ),
            }
        )
    return {"sources": sources, "source_limit_reached": len(candidates) > 16}


def windows_bundled_executable_selection(package: Path) -> dict:
    report = bundled_executable_selection(
        package,
        resources=package / "app/resources",
        semantic_anchors=_WINDOWS_RUNTIME_ANCHORS,
        module_definitions=_WINDOWS_RUNTIME_MODULES,
    )
    module_observed = {
        module
        for source in report["sources"]
        for module in source.get("module_definitions_seen", [])
    }
    module_captured = {
        reference["module_id"]
        for source in report["sources"]
        for reference in source["references"]
        if reference.get("reference_kind") == "public_module_observation"
    }
    report["module_capture"] = {
        "requested_modules": list(_WINDOWS_RUNTIME_MODULES),
        "observed_modules": sorted(module_observed),
        "captured_modules": sorted(module_captured),
        "uncaptured_modules": sorted(set(_WINDOWS_RUNTIME_MODULES) - module_captured),
        "definitions_resolved": False,
        "status": "unresolved",
        "truncated": bool(
            report.get("resource_outside_bundle")
            or report["source_limit_reached"]
            or any(
                source["truncated"]
                or source.get("module_definitions_omitted")
                or any(
                    reference.get("context_truncated")
                    for reference in source["references"]
                    if reference.get("reference_kind") == "public_module_observation"
                )
                for source in report["sources"]
            )
        ),
    }
    observed = {
        name for source in report["sources"] for name in source.get("semantic_anchors_seen", [])
    }
    captured = {
        reference["variable"]
        for source in report["sources"]
        for reference in source["references"]
        if reference.get("reference_kind") == "semantic"
    }
    report["semantic_capture"] = {
        "requested_anchors": list(_WINDOWS_RUNTIME_ANCHORS),
        "observed_anchors": sorted(observed),
        "captured_anchors": sorted(captured),
        "uncaptured_anchors": sorted(set(_WINDOWS_RUNTIME_ANCHORS) - captured),
        "unresolved_anchors": list(_WINDOWS_RUNTIME_ANCHORS),
        "definitions_resolved": False,
        "truncated": bool(
            report.get("resource_outside_bundle")
            or report["source_limit_reached"]
            or any(
                source["truncated"]
                or source.get("semantic_references_omitted")
                or any(reference.get("context_truncated") for reference in source["references"])
                for source in report["sources"]
            )
        ),
    }
    report["public_build_flag"] = {
        "flag": "codexWindowsAppContainedCore",
        "source_member": "app.asar/package.json",
        "status": "unresolved",
        "reason": "getter_mapping_not_established",
    }
    report["application_manifest"] = _windows_application_manifest(package)
    return report


def _windows_application_manifest(package: Path) -> dict:
    def unresolved(reason):
        return {"status": "unresolved", "reason": reason}

    try:
        root = package.resolve()
        path = root / "AppxManifest.xml"
        if path.is_symlink() or path.is_junction() or not path.resolve().is_relative_to(root):
            return unresolved("outside_package")
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            return unresolved("not_regular")
        if info.st_size > _MANIFEST_BYTE_LIMIT:
            return unresolved("size_limit")
        with path.open("rb") as stream:
            data = stream.read(_MANIFEST_BYTE_LIMIT + 1)
        if len(data) > _MANIFEST_BYTE_LIMIT:
            return unresolved("size_limit")
        text = data.decode("utf-8-sig")
        if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
            return unresolved("unsupported_xml")
        if "\x00" in text:
            return unresolved("invalid_xml")
        manifest = ET.fromstring(text)
        if manifest.tag.rsplit("}", 1)[-1] != "Package":
            return unresolved("invalid_xml")
        applications = manifest.findall("./{*}Applications/{*}Application")
        if not applications:
            return unresolved("no_applications")
        if len(applications) > _MANIFEST_APPLICATION_LIMIT:
            return unresolved("entry_limit")
        executables = []
        for application in applications:
            value = application.get("Executable", "")
            relative = PureWindowsPath(value)
            if (
                not value
                or len(value) > _MANIFEST_PATH_LIMIT
                or relative.drive
                or relative.root
                or not relative.parts
                or any(
                    part == ".."
                    or part.endswith((" ", "."))
                    or any(character in '<>:"|?*' or ord(character) < 32 for character in part)
                    for part in relative.parts
                )
            ):
                return unresolved("invalid_executable")
            if not root.joinpath(*relative.parts).resolve().is_relative_to(root):
                return unresolved("outside_package")
            executables.append(relative.as_posix())
        return {
            "status": "captured",
            "declared_application_executables": executables,
            "application_count": len(applications),
        }
    except FileNotFoundError:
        return unresolved("missing")
    except (UnicodeDecodeError, ET.ParseError):
        return unresolved("invalid_xml")
    except (OSError, RuntimeError):
        return unresolved("io_error")


def process_handoff_metadata(
    root_pid: int, listing: str, commands: dict[int, str], bundle: Path
) -> dict:
    processes = {}
    for line in listing.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
            processes[int(fields[0])] = (int(fields[1]), fields[2])
    selected, pending, seen = [], [root_pid], set()
    while pending and len(selected) < 64:
        pid = pending.pop(0)
        if pid in seen or pid not in processes:
            continue
        seen.add(pid)
        parent, executable = processes[pid]
        basename = Path(executable).name
        if pid == root_pid:
            kind = "gui"
        elif basename == "codex":
            kind = "native_cli"
        elif basename == "ug-codex-desktop":
            kind = "adapter"
        elif re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", basename, re.IGNORECASE):
            kind = "python"
        else:
            kind = "other"
        row = {
            "pid": pid,
            "parent_pid": parent,
            "kind": kind,
            "arguments_available": pid in commands,
        }
        resolved = Path(executable).resolve()
        if resolved.is_relative_to(bundle.resolve()):
            row["bundle_executable"] = resolved.relative_to(bundle.resolve()).as_posix()
        if pid in commands:
            try:
                args = shlex.split(commands[pid])
                row.update(
                    {
                        "arguments_parsed": True,
                        "argument_count": min(max(0, len(args) - 1), 256),
                        "app_server_position_with_executable": min(args.index("app-server"), 256)
                        if "app-server" in args
                        else -1,
                        "adapter_argument_present": any(
                            Path(value).name == "ug-codex-desktop" for value in args
                        ),
                        "known_config_flag": any(
                            value in {"-c", "--config"} or value.startswith("--config=")
                            for value in args
                        ),
                        "known_listen_flag": "--listen" in args,
                    }
                )
            except ValueError:
                row["arguments_parsed"] = False
        selected.append(row)
        pending.extend(sorted(child for child, (ppid, _) in processes.items() if ppid == pid))
    return {"root_found": root_pid in processes, "processes": selected, "truncated": bool(pending)}


def macos_process_handoff(root_pid: int, bundle: Path) -> dict:
    def query(args):
        return subprocess.run(
            ["/bin/ps", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        )

    try:
        result = query(["-axo", "pid=,ppid=,comm="])
    except (OSError, subprocess.SubprocessError):
        return {"available": False, "error_kind": "process"}
    if result.returncode:
        return {"available": False, "error_kind": "process"}
    listing = result.stdout
    initial = process_handoff_metadata(root_pid, listing, {}, bundle)
    commands = {}
    failed = 0
    deadline = time.monotonic() + 20
    relevant = [
        row for row in initial["processes"] if row["kind"] in {"native_cli", "adapter", "python"}
    ]
    for row in relevant[:8]:
        if time.monotonic() >= deadline:
            break
        try:
            result = query(["-ww", "-p", str(row["pid"]), "-o", "args="])
        except (OSError, subprocess.SubprocessError):
            failed += 1
            continue
        if result.returncode:
            failed += 1
        else:
            commands[row["pid"]] = result.stdout.strip()
    return {
        "available": True,
        "failed_argument_queries": failed,
        "argument_query_limit_reached": len(relevant) > 8,
        **process_handoff_metadata(root_pid, listing, commands, bundle),
    }
