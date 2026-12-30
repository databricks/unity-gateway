"""Filesystem and OS-boundary checks for the prepared Windows Desktop journey."""

import io
import json
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.integration.utils import windows_app
from tests.integration.utils.codex_handoff import (
    bundled_executable_selection,
    windows_bundled_executable_selection,
)


def native_pe(path, *, machine=0x8664, characteristics=2):
    data = bytearray(152)
    data[:2] = b"MZ"
    data[60:64] = (128).to_bytes(4, "little")
    data[128:132] = b"PE\0\0"
    data[132:134] = machine.to_bytes(2, "little")
    data[150:152] = characteristics.to_bytes(2, "little")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_pinned_resource_origin_selects_native_without_dropping_other_inventory(tmp_path):
    package = tmp_path / "installed"
    native_pe(package / "app/Codex.exe")
    expected = native_pe(package / "app/resources/codex.exe")
    reports = []
    with pytest.raises(AssertionError, match="exactly one native"):
        windows_app.windows_bundled_codex(package)
    assert (
        windows_app.windows_bundled_codex(
            package, resources=package / "app/resources", record_inventory=reports.append
        )
        == expected
    )
    assert reports[0]["candidate_count"] == 2
    assert set(reports[0]["eligible_candidate_paths"]) == {
        "app/Codex.exe",
        "app/resources/codex.exe",
    }


@pytest.mark.parametrize(
    "invalid",
    [
        "missing-resources",
        "missing-file",
        "text",
        "dll",
        "machine",
        "offset",
        "directory",
        "nested-file",
    ],
)
def test_pinned_resource_origin_never_falls_back_to_other_native(tmp_path, invalid):
    package = tmp_path / "installed"
    native_pe(package / "app/Codex.exe")
    resources = package / "app/resources"
    candidate = resources / "codex.exe"
    if invalid != "missing-resources":
        resources.mkdir()
    if invalid in {"dll", "machine", "offset"}:
        native_pe(
            candidate,
            machine=0 if invalid == "machine" else 0x8664,
            characteristics=0x2002 if invalid == "dll" else 2,
        )
    if invalid == "text":
        candidate.write_text("not native")
    elif invalid == "offset":
        data = bytearray(candidate.read_bytes())
        data[60:64] = (2**31).to_bytes(4, "little")
        candidate.write_bytes(data)
    elif invalid == "directory":
        candidate.mkdir()
    elif invalid == "nested-file":
        native_pe(resources / "nested/codex.exe")
    with pytest.raises(AssertionError):
        windows_app.windows_bundled_codex(package, resources=resources)


def test_pinned_resources_refuses_external_directory_without_reading_its_native(
    tmp_path, monkeypatch
):
    package = tmp_path / "installed"
    native_pe(package / "app/Codex.exe")
    outside = tmp_path / "outside"
    external = native_pe(outside / "codex.exe")
    original = Path.open

    def refuse_external(path, *args, **kwargs):
        assert path != external, "External native was opened"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse_external)
    with pytest.raises(AssertionError, match="inside the installed package"):
        windows_app.windows_bundled_codex(package, resources=outside)


def test_pinned_resources_rejects_parent_traversal(tmp_path):
    native_pe(tmp_path / "app/resources/codex.exe")
    with pytest.raises(AssertionError, match="parent traversal"):
        windows_app.windows_bundled_codex(tmp_path, resources=tmp_path / "app/../app/resources")


@pytest.mark.parametrize("link_kind", ["symlink", "junction"])
@pytest.mark.parametrize("boundary", ["ancestor", "resources", "native-file"])
def test_pinned_resource_origin_refuses_linked_boundaries(
    tmp_path, monkeypatch, link_kind, boundary
):
    """Creating links needs Windows privileges; replace only the filesystem link-status boundary."""
    native_pe(tmp_path / "app/Codex.exe")
    expected = native_pe(tmp_path / "app/resources/codex.exe")
    linked = {"ancestor": tmp_path / "app", "resources": expected.parent, "native-file": expected}[
        boundary
    ]
    method = "is_symlink" if link_kind == "symlink" else "is_junction"
    original = getattr(Path, method)
    monkeypatch.setattr(Path, method, lambda path: path == linked or original(path))
    with pytest.raises(AssertionError):
        windows_app.windows_bundled_codex(tmp_path, resources=expected.parent)


@pytest.mark.parametrize("alias_kind", ["file", "directory"])
def test_pinned_resource_origin_refuses_case_aliases(tmp_path, monkeypatch, alias_kind):
    """Use real aliases when supported; default Windows case folding needs an enumeration boundary replacement."""
    canonical = native_pe(tmp_path / "app/resources/codex.exe")
    alias = native_pe(
        tmp_path
        / ("app/resources/CODEX.EXE" if alias_kind == "file" else "app/Resources/codex.exe")
    )
    if canonical.samefile(alias):
        original = windows_app.os.scandir
        directory = canonical.parent if alias_kind == "file" else canonical.parent.parent
        path = alias if alias_kind == "file" else alias.parent

        @contextmanager
        def with_alias(current):
            with original(current) as entries:
                copied = list(entries)
            if current == directory:
                copied.append(
                    SimpleNamespace(
                        path=str(path),
                        name=path.name,
                        is_dir=lambda **kwargs: alias_kind == "directory",
                    )
                )
            yield iter(copied)

        monkeypatch.setattr(windows_app.os, "scandir", with_alias)
    reports = []
    with pytest.raises(AssertionError, match="exactly one canonical"):
        windows_app.windows_bundled_codex(
            tmp_path, resources=canonical.parent, record_inventory=reports.append
        )
    assert reports[0]["candidate_count"] == 2


@pytest.mark.parametrize("failure", ["unreadable", "budget"])
def test_pinned_resource_selector_still_requires_complete_bounded_scan(
    tmp_path, monkeypatch, failure
):
    """Only the unreadable-directory OS boundary is replaced; candidate and budget files are real."""
    canonical = native_pe(tmp_path / "app/resources/codex.exe")
    native_pe(tmp_path / "app/Codex.exe")
    if failure == "budget":
        monkeypatch.setattr(windows_app, "BUNDLED_CODEX_ENTRY_LIMIT", 3)
        expected = AssertionError
    else:
        blocked = tmp_path / "unrelated"
        blocked.mkdir()
        original = windows_app.os.scandir

        def unreadable(path):
            if path == blocked:
                raise PermissionError("Unreadable package subtree")
            return original(path)

        monkeypatch.setattr(windows_app.os, "scandir", unreadable)
        expected = PermissionError
    with pytest.raises(expected):
        windows_app.windows_bundled_codex(tmp_path, resources=canonical.parent)


@pytest.mark.parametrize("machine", [0x14C, 0x8664, 0xAA64])
def test_bundled_cli_requires_one_native_pe_inside_package(tmp_path, machine):
    expected = native_pe(tmp_path / "installed/app/resources/runtime/codex.exe", machine=machine)
    (tmp_path / "installed/unrelated.exe").write_bytes(b"unrelated")
    assert windows_app.windows_bundled_codex(tmp_path / "installed") == expected


def test_bundled_cli_scans_nested_dependencies_without_losing_ambiguity_checks(tmp_path):
    package = tmp_path / "installed"
    expected = native_pe(package / "runtime/codex.exe")
    nested = package / "app/resources"
    for dependency in "abcde":
        nested = nested / "node_modules" / dependency
    nested = nested / "lib"
    nested.mkdir(parents=True)
    (nested / "package.json").write_text("{}")
    assert windows_app.windows_bundled_codex(package) == expected

    other = native_pe(nested / "codex.exe")
    with pytest.raises(AssertionError, match="exactly one native"):
        windows_app.windows_bundled_codex(package)
    expected.unlink()
    assert windows_app.windows_bundled_codex(package) == other


@pytest.mark.parametrize("candidate_count", [0, 1, 2, 17])
def test_bundled_cli_records_bounded_relative_inventory_before_guard(tmp_path, candidate_count):
    package = tmp_path / "private-parent/installed"
    package.mkdir(parents=True)
    candidates = [
        native_pe(package / f"runtime-{index}/codex.exe") for index in range(candidate_count)
    ]
    reports = []
    if candidate_count == 1:
        assert (
            windows_app.windows_bundled_codex(package, record_inventory=reports.append)
            == candidates[0]
        )
    else:
        with pytest.raises(AssertionError, match="exactly one native"):
            windows_app.windows_bundled_codex(package, record_inventory=reports.append)
    assert len(reports) == 1
    report = reports[0]
    assert report["scan_complete"] is True
    assert report["entry_count"] == candidate_count * 2
    assert report["entry_limit"] == 20_000
    assert report["candidate_count"] == candidate_count
    expected = {candidate.relative_to(package).as_posix() for candidate in candidates}
    assert len(report["eligible_candidate_paths"]) == min(candidate_count, 16)
    assert set(report["eligible_candidate_paths"]) <= expected
    assert report["candidate_paths_truncated"] is (candidate_count > 16)
    assert "private-parent" not in json.dumps(report)
    assert str(tmp_path) not in json.dumps(report)


def test_inventory_path_omission_keeps_all_candidates_in_ambiguity_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(windows_app, "BUNDLED_CODEX_CANDIDATE_PATH_LIMIT", 8)
    native_pe(tmp_path / "runtime-a/codex.exe")
    native_pe(tmp_path / "runtime-b/codex.exe")
    reports = []
    with pytest.raises(AssertionError, match="exactly one native"):
        windows_app.windows_bundled_codex(tmp_path, record_inventory=reports.append)
    assert reports[0]["candidate_count"] == 2
    assert reports[0]["eligible_candidate_paths"] == []
    assert reports[0]["candidate_paths_truncated"] is True


def test_windows_public_resource_capture_preserves_mac_default_and_excludes_other_files(tmp_path):
    package = tmp_path / "installed"
    resources = package / "app/resources"
    resources.mkdir(parents=True)
    (resources / "app.asar").write_bytes(b"public:process.env.CODEX_CLI_PATH||bundledCli();")
    (resources / "settings.json").write_text("CODEX_CLI_PATH private-settings")
    mac_resources = package / "Contents/Resources"
    mac_resources.mkdir(parents=True)
    (mac_resources / "app.asar").write_bytes(b"public:process.env.CODEX_APP_SERVER_PATH;")
    evidence = bundled_executable_selection(package, resources=resources)
    assert evidence["sources"][0]["path"] == "app.asar"
    reference = evidence["sources"][0]["references"][0]
    assert reference["variable"] == "CODEX_CLI_PATH"
    assert "bundledCli()" in reference["context"]
    assert "private-settings" not in json.dumps(evidence)
    assert str(tmp_path) not in json.dumps(evidence)
    default = bundled_executable_selection(package)
    assert default["sources"][0]["references"][0]["variable"] == "CODEX_APP_SERVER_PATH"


def test_windows_public_resource_capture_refuses_external_directory(tmp_path):
    package = tmp_path / "installed"
    package.mkdir()
    outside = tmp_path / "private-data"
    outside.mkdir()
    (outside / "app.asar").write_text("CODEX_CLI_PATH private-outside-value")
    evidence = bundled_executable_selection(package, resources=outside)
    assert evidence["resource_outside_bundle"] is True
    assert evidence["sources"] == []
    assert "private" not in json.dumps(evidence)


def test_windows_public_resource_capture_retains_source_reference_and_context_caps(tmp_path):
    package = tmp_path / "installed"
    resources = package / "app/resources"
    resources.mkdir(parents=True)
    names = (
        "CODEX_CLI_PATH",
        "CODEX_APP_SERVER_PATH",
        "CODEX_APP_SERVER_EXECUTABLE",
        "CODEX_APP_RUNTIME_CLI_PATH",
    )
    source = " ".join(name for name in names for _ in range(5))
    (resources / "app.asar").write_text(source + " " * 40000 + "outside-public-context")
    for index in range(17):
        (resources / f"source-{index:02}.js").write_text("public:CODEX_CLI_PATH;")
    evidence = bundled_executable_selection(package, resources=resources)
    assert len(evidence["sources"]) == 16
    assert evidence["source_limit_reached"] is True
    first = evidence["sources"][0]
    assert first["truncated"] is True
    assert len(first["references"]) == 16
    for reference in first["references"]:
        after = 32768 if reference["variable"] == "CODEX_APP_RUNTIME_CLI_PATH" else 768
        assert len(reference["context"]) <= 384 + len(reference["variable"]) + after
    assert "outside-public-context" not in json.dumps(evidence)


def write_application_manifest(package, executables):
    package.mkdir(parents=True, exist_ok=True)
    root = ET.Element(
        "Package", xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
    )
    applications = ET.SubElement(root, "Applications")
    for executable in executables:
        ET.SubElement(applications, "Application", Executable=executable)
    path = package / "AppxManifest.xml"
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
    return path


def test_windows_semantics_capture_nearby_public_definitions_without_claiming_resolution(tmp_path):
    resources = tmp_path / "app/resources"
    resources.mkdir(parents=True)
    code = (
        "outside-before" + " " * 20000 + "publicImport(); CODEX_CLI_PATH; "
        "CODEX_WINDOWS_REGISTERED_CORE; publicDefinition(); codexWindowsAppContainedCore; "
        + " " * 20000
        + "outside-after"
    )
    (resources / "app.asar").write_text(code)
    (resources / "app").mkdir()
    (resources / "app/package.json").write_text(
        '{"codexWindowsAppContainedCore":true,"private-getter-data":1}'
    )
    evidence = windows_bundled_executable_selection(tmp_path)
    references = evidence["sources"][0]["references"]
    assert references[0]["variable"] == "CODEX_CLI_PATH"
    semantic = [
        reference for reference in references if reference.get("reference_kind") == "semantic"
    ]
    assert len(semantic) == 2
    for reference in semantic:
        assert "publicImport()" in reference["context"]
        assert "publicDefinition()" in reference["context"]
        assert "outside-before" not in reference["context"]
        assert "outside-after" not in reference["context"]
        assert len(reference["context"]) <= 32768 + len(reference["variable"])
        assert reference["context_truncated"] is True
        assert reference["definitions_resolved"] is False
    assert evidence["semantic_capture"]["uncaptured_anchors"] == []
    assert evidence["semantic_capture"]["definitions_resolved"] is False
    assert len(evidence["semantic_capture"]["unresolved_anchors"]) == 2
    assert evidence["public_build_flag"] == {
        "flag": "codexWindowsAppContainedCore",
        "source_member": "app.asar/package.json",
        "status": "unresolved",
        "reason": "getter_mapping_not_established",
    }
    assert "private-getter-data" not in json.dumps(evidence)
    assert str(tmp_path) not in json.dumps(evidence)
    default = bundled_executable_selection(tmp_path, resources=resources)
    assert set(default) == {"sources", "source_limit_reached"}
    assert [reference["variable"] for reference in default["sources"][0]["references"]] == [
        "CODEX_CLI_PATH"
    ]


def test_windows_semantics_never_crowd_out_existing_runtime_references(tmp_path):
    resources = tmp_path / "app/resources"
    resources.mkdir(parents=True)
    names = (
        "CODEX_CLI_PATH",
        "CODEX_APP_SERVER_PATH",
        "CODEX_APP_SERVER_EXECUTABLE",
        "CODEX_APP_RUNTIME_CLI_PATH",
    )
    (resources / "app.asar").write_text(
        " ".join(name for name in names for _ in range(4))
        + ";CODEX_WINDOWS_REGISTERED_CORE;codexWindowsAppContainedCore;"
    )
    before = bundled_executable_selection(tmp_path, resources=resources)
    after = windows_bundled_executable_selection(tmp_path)
    references = after["sources"][0]["references"]
    assert references == before["sources"][0]["references"]
    assert len(references) == 16
    assert (
        sum(reference["variable"] == "CODEX_APP_RUNTIME_CLI_PATH" for reference in references) == 4
    )
    assert after["sources"][0]["semantic_references_omitted"] is True
    assert after["semantic_capture"]["captured_anchors"] == []
    assert len(after["semantic_capture"]["uncaptured_anchors"]) == 2
    assert after["semantic_capture"]["truncated"] is True
    assert after["semantic_capture"]["definitions_resolved"] is False


def test_windows_semantics_keep_per_anchor_and_source_caps(tmp_path):
    resources = tmp_path / "app/resources"
    resources.mkdir(parents=True)
    code = "CODEX_WINDOWS_REGISTERED_CORE;codexWindowsAppContainedCore;" * 5
    (resources / "app.asar").write_text(code)
    for index in range(17):
        (resources / f"source-{index:02}.js").write_text(code)
    evidence = windows_bundled_executable_selection(tmp_path)
    assert len(evidence["sources"]) == 16
    assert evidence["source_limit_reached"] is True
    for source in evidence["sources"]:
        assert len(source["references"]) == 8
        assert source["semantic_references_omitted"] is True
        assert all(reference["definitions_resolved"] is False for reference in source["references"])
    assert evidence["semantic_capture"]["truncated"] is True


def test_windows_semantics_missing_anchors_remain_unresolved(tmp_path):
    (tmp_path / "app/resources").mkdir(parents=True)
    (tmp_path / "app/resources/app.asar").write_text("public-code-without-runtime-anchors")
    evidence = windows_bundled_executable_selection(tmp_path)
    assert len(evidence["semantic_capture"]["uncaptured_anchors"]) == 2
    assert evidence["semantic_capture"]["definitions_resolved"] is False
    assert (
        evidence["semantic_capture"]["unresolved_anchors"]
        == evidence["semantic_capture"]["requested_anchors"]
    )


@pytest.mark.parametrize(
    "declared,expected",
    [
        ([r"app\Codex.exe"], ["app/Codex.exe"]),
        (
            ["app/Codex.exe", "app/resources/codex.exe"],
            ["app/Codex.exe", "app/resources/codex.exe"],
        ),
    ],
    ids=["backslash", "multiple"],
)
def test_public_manifest_projects_declared_relative_executables_only(tmp_path, declared, expected):
    write_application_manifest(tmp_path, declared)
    evidence = windows_bundled_executable_selection(tmp_path)
    assert evidence["application_manifest"] == {
        "status": "captured",
        "declared_application_executables": expected,
        "application_count": len(declared),
    }
    assert str(tmp_path) not in json.dumps(evidence)


@pytest.mark.parametrize(
    "invalid",
    [
        "drive",
        "drive-relative",
        "unc",
        "rooted",
        "parent",
        "nested-parent",
        "backslash-parent",
        "ads",
        "empty",
        "long",
        "trailing-space",
        "wildcard",
    ],
)
def test_public_manifest_refuses_unsafe_windows_paths_without_exporting_them(tmp_path, invalid):
    values = {
        "drive": r"C:\private\secret.exe",
        "drive-relative": "C:secret.exe",
        "unc": r"\\private-server\share\secret.exe",
        "rooted": r"\private\secret.exe",
        "parent": "../private-secret.exe",
        "nested-parent": "app/../private-secret.exe",
        "backslash-parent": r"app\..\private-secret.exe",
        "ads": "app/private.exe:secret",
        "empty": "",
        "long": "x" * 4097,
        "trailing-space": "app/private.exe ",
        "wildcard": "app/private*.exe",
    }
    write_application_manifest(tmp_path, [values[invalid]])
    evidence = windows_bundled_executable_selection(tmp_path)
    assert evidence["application_manifest"] == {
        "status": "unresolved",
        "reason": "invalid_executable",
    }
    assert "private" not in json.dumps(evidence)


@pytest.mark.parametrize(
    "problem,reason",
    [
        ("missing", "missing"),
        ("directory", "not_regular"),
        ("oversized", "size_limit"),
        ("xml", "invalid_xml"),
        ("entities", "unsupported_xml"),
        ("utf16", "invalid_xml"),
        ("many", "entry_limit"),
        ("empty", "no_applications"),
    ],
)
def test_public_manifest_reports_bounded_fixed_failures(tmp_path, problem, reason):
    path = tmp_path / "AppxManifest.xml"
    if problem == "directory":
        path.mkdir()
    elif problem == "oversized":
        path.write_bytes(b"x" * (256 * 1024 + 1))
    elif problem == "xml":
        path.write_text("<Package>private-xml")
    elif problem == "entities":
        path.write_text('<!DOCTYPE Package [<!ENTITY p "private-entity">]><Package>&p;</Package>')
    elif problem == "utf16":
        path.write_bytes("<Package>private-xml</Package>".encode("utf-16"))
    elif problem == "many":
        write_application_manifest(tmp_path, [f"app/client-{index}.exe" for index in range(17)])
    elif problem == "empty":
        write_application_manifest(tmp_path, [])
    evidence = windows_bundled_executable_selection(tmp_path)
    assert evidence["application_manifest"] == {"status": "unresolved", "reason": reason}
    assert "private" not in json.dumps(evidence)


def test_public_manifest_io_failure_never_exports_exception_text(tmp_path, monkeypatch):
    """Permission behavior differs across OSes; replace only the manifest open boundary."""
    path = write_application_manifest(tmp_path, ["app/client.exe"])
    original = Path.open

    def denied(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("private-error-value")
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied)
    evidence = windows_bundled_executable_selection(tmp_path)
    assert evidence["application_manifest"] == {"status": "unresolved", "reason": "io_error"}
    assert "private" not in json.dumps(evidence)


@pytest.mark.parametrize("boundary", ["manifest", "executable"])
def test_public_manifest_rejects_resolved_paths_outside_package(tmp_path, monkeypatch, boundary):
    """Replace link resolution, which otherwise needs Windows symlink privileges."""
    package = tmp_path / "installed"
    manifest = write_application_manifest(package, ["app/client.exe"])
    outside = tmp_path / "private-data"
    outside.mkdir()
    target = manifest if boundary == "manifest" else package / "app/client.exe"
    original = Path.resolve
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda candidate, *args, **kwargs: (
            outside if candidate == target else original(candidate, *args, **kwargs)
        ),
    )
    evidence = windows_bundled_executable_selection(package)
    assert evidence["application_manifest"] == {"status": "unresolved", "reason": "outside_package"}
    assert "private" not in json.dumps(evidence)


def test_manifest_observation_never_selects_between_native_candidates(tmp_path):
    native_pe(tmp_path / "app/Codex.exe")
    native_pe(tmp_path / "app/resources/codex.exe")
    write_application_manifest(tmp_path, ["app/Codex.exe"])
    evidence = windows_bundled_executable_selection(tmp_path)
    assert evidence["application_manifest"]["declared_application_executables"] == ["app/Codex.exe"]
    with pytest.raises(AssertionError, match="exactly one native"):
        windows_app.windows_bundled_codex(tmp_path)


@pytest.mark.parametrize("invalid", ["missing", "text", "dll", "machine", "ambiguous", "offset"])
def test_bundled_cli_refuses_missing_invalid_or_ambiguous_package(tmp_path, invalid):
    package = tmp_path / "installed"
    package.mkdir()
    candidate = package / "runtime/codex.exe"
    if invalid != "missing":
        native_pe(
            candidate,
            machine=0 if invalid == "machine" else 0x8664,
            characteristics=0x2002 if invalid == "dll" else 2,
        )
    if invalid == "text":
        candidate.write_text("not a native runtime")
    elif invalid == "offset":
        data = bytearray(candidate.read_bytes())
        data[60:64] = (2**31).to_bytes(4, "little")
        candidate.write_bytes(data)
    elif invalid == "ambiguous":
        native_pe(package / "another/codex.exe")
    with pytest.raises(AssertionError, match="exactly one native"):
        windows_app.windows_bundled_codex(package)


def test_bundled_cli_discovery_is_depth_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(windows_app, "BUNDLED_CODEX_ENTRY_LIMIT", 8)
    native_pe(tmp_path.joinpath(*(["nested"] * 13), "codex.exe"))
    with pytest.raises(AssertionError, match="limit"):
        windows_app.windows_bundled_codex(tmp_path)


def test_bundled_cli_refuses_incomplete_or_over_budget_scan(tmp_path, monkeypatch):
    """An unreadable directory needs an OS-boundary replacement; budget checks use real files."""
    scandir = windows_app.os.scandir
    native_pe(tmp_path / "runtime/codex.exe")
    blocked = tmp_path / "unreadable"
    blocked.mkdir()

    def unreadable(path):
        if path == blocked:
            raise PermissionError("unreadable package directory")
        return scandir(path)

    monkeypatch.setattr(windows_app.os, "scandir", unreadable)
    with pytest.raises(PermissionError, match="unreadable package"):
        windows_app.windows_bundled_codex(tmp_path)
    monkeypatch.setattr(windows_app.os, "scandir", scandir)
    blocked.rmdir()
    monkeypatch.setattr(windows_app, "BUNDLED_CODEX_ENTRY_LIMIT", 4)
    for name in "abc":
        (tmp_path / name).touch()
    with pytest.raises(AssertionError, match="limit"):
        windows_app.windows_bundled_codex(tmp_path)


@pytest.mark.parametrize("link_kind", ["file", "directory"])
def test_bundled_cli_never_follows_package_links(tmp_path, monkeypatch, link_kind):
    """Link creation needs Windows privileges; replace only the link-status OS boundary."""
    package = tmp_path / "installed"
    candidate = native_pe(package / ("codex.exe" if link_kind == "file" else "runtime/codex.exe"))
    link = candidate if link_kind == "file" else candidate.parent
    is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == link or is_symlink(path))
    with pytest.raises(AssertionError, match="exactly one native"):
        windows_app.windows_bundled_codex(package)


def test_gui_selection_matches_only_owned_visible_exact_image(tmp_path):
    expected = tmp_path / "installed/app/ChatGPT.exe"
    images = {
        11: tmp_path / "ug.exe",
        22: expected,
        33: expected,
        44: tmp_path / "foreign/ChatGPT.exe",
    }
    assert windows_app._select_gui_pid(images, {22, 44, 99}, expected) == 22
    assert windows_app._select_gui_pid(images, {44, 99}, expected) is None
    with pytest.raises(AssertionError, match="Multiple owned"):
        windows_app._select_gui_pid(images, {22, 33}, expected)


def gui_discovery_fixture(tmp_path):
    executable = tmp_path / "private-package/app/ChatGPT.exe"
    executable.parent.mkdir(parents=True)
    executable.touch()
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()

    def record(name, value):
        (artifacts / name).write_text(json.dumps(value))

    app = object.__new__(windows_app.WindowsApp)
    app.package_root = tmp_path / "private-package"
    app.executable = str(executable)
    app.proc = SimpleNamespace(poll=lambda: None, pid=11)
    app.job = object()
    app.name = "gui"
    app.session = SimpleNamespace(record=record)
    return app, executable, artifacts


def test_gui_discovery_ignores_nonvisible_owned_query_denial(tmp_path, monkeypatch):
    """Native inventories/image lookup are OS boundaries; the real waiter and files remain active."""
    app, expected, artifacts = gui_discovery_fixture(tmp_path)
    queried = []

    def owned(job):
        return [11, 22]

    def visible():
        return {22}

    def image(pid):
        queried.append(pid)
        if pid == 11:
            error = PermissionError("synthetic private image denial")
            error.winerror = 5
            raise error
        return expected

    monkeypatch.setattr(windows_app, "_job_process_ids", owned)
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", visible)
    monkeypatch.setattr(windows_app, "_process_image", image)
    assert app._wait_for_gui(timeout=0) == 22
    assert queried == [22]
    report = json.loads((artifacts / "gui-gui-discovery.json").read_text())
    assert report["success"] is True
    assert report["owned_count"] == 2
    assert report["visible_count"] == report["visible_owned_count"] == 1
    assert report["image_query_count"] == 1


@pytest.mark.parametrize("other_gui", [False, True], ids=["only-denied", "alongside-exact-image"])
def test_gui_discovery_visible_owned_denial_still_fails_without_raw_values(
    tmp_path, monkeypatch, other_gui
):
    app, expected, artifacts = gui_discovery_fixture(tmp_path)
    denied = PermissionError("private-image-error-message")
    denied.winerror = 5
    owned = [22, 33] if other_gui else [33]
    queried = []

    def image(pid):
        queried.append(pid)
        if pid == 33:
            raise denied
        return expected

    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: owned)
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", lambda: set(owned))
    monkeypatch.setattr(windows_app, "_process_image", image)
    with pytest.raises(PermissionError) as caught:
        app._wait_for_gui(timeout=0)
    assert caught.value is denied
    report = json.loads((artifacts / "gui-gui-discovery.json").read_text())
    assert report["success"] is False
    assert report["error_kind"] == "access_denied"
    assert report["stage"] == "image"
    assert report["winerror_present"] is True and report["winerror"] == 5
    assert report["image_query_failed"] is True
    assert report["failed_candidate_owned"] is report["failed_candidate_visible"] is True
    assert "private" not in json.dumps(report)
    assert str(expected) not in json.dumps(report)
    assert not any("pid" in field or "path" in field for field in report)


def test_gui_discovery_never_queries_or_selects_visible_out_of_job_process(tmp_path, monkeypatch):
    app, expected, artifacts = gui_discovery_fixture(tmp_path)
    queried = []
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [11])
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", lambda: {22})
    monkeypatch.setattr(windows_app, "_process_image", lambda pid: queried.append(pid) or expected)
    with pytest.raises(AssertionError, match="one owned Desktop GUI"):
        app._wait_for_gui(timeout=0)
    assert queried == []
    report = json.loads((artifacts / "gui-gui-discovery.json").read_text())
    assert report["visible_owned_count"] == report["image_query_count"] == 0
    assert report["stage"] == "wait" and report["success"] is False


def test_gui_discovery_still_refuses_multiple_visible_owned_exact_images(tmp_path, monkeypatch):
    app, expected, artifacts = gui_discovery_fixture(tmp_path)
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [22, 33])
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", lambda: {22, 33})
    monkeypatch.setattr(windows_app, "_process_image", lambda pid: expected)
    with pytest.raises(AssertionError, match="Multiple owned"):
        app._wait_for_gui(timeout=0)
    report = json.loads((artifacts / "gui-gui-discovery.json").read_text())
    assert (
        report["visible_owned_count"]
        == report["image_query_count"]
        == report["image_found_count"]
        == 2
    )
    assert report["stage"] == "selection" and report["error_kind"] == "assertion"


@pytest.mark.parametrize("missing", [False, True], ids=["wrong-image", "exited-image"])
def test_gui_discovery_no_matching_image_retains_failure(tmp_path, monkeypatch, missing):
    app, expected, artifacts = gui_discovery_fixture(tmp_path)
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [22])
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", lambda: {22})
    monkeypatch.setattr(
        windows_app,
        "_process_image",
        lambda pid: None if missing else tmp_path / "other/ChatGPT.exe",
    )
    with pytest.raises(AssertionError, match="one owned Desktop GUI"):
        app._wait_for_gui(timeout=0)
    report = json.loads((artifacts / "gui-gui-discovery.json").read_text())
    assert report["missing_image_count"] == int(missing)
    assert report["image_query_failed"] is False
    assert report["stage"] == "wait"


@pytest.mark.parametrize("stage", ["owned", "visible"])
def test_gui_discovery_inventory_failure_is_indeterminate_and_never_skipped(
    tmp_path, monkeypatch, stage
):
    app, expected, artifacts = gui_discovery_fixture(tmp_path)
    denied = OSError("private-inventory-message")
    denied.winerror = 5

    def fail(*args):
        raise denied

    monkeypatch.setattr(
        windows_app, "_job_process_ids", fail if stage == "owned" else lambda job: [22]
    )
    monkeypatch.setattr(
        windows_app, "_visible_window_process_ids", fail if stage == "visible" else lambda: {22}
    )
    monkeypatch.setattr(
        windows_app,
        "_process_image",
        lambda pid: pytest.fail("Image queried after failed inventory"),
    )
    with pytest.raises(OSError) as caught:
        app._wait_for_gui(timeout=0)
    assert caught.value is denied
    report = json.loads((artifacts / "gui-gui-discovery.json").read_text())
    assert report["stage"] == stage
    assert report["image_query_failed"] is False
    assert report["owned_observed"] is (stage == "visible")
    assert report["visible_observed"] is False
    assert "private" not in json.dumps(report)


def test_gui_discovery_counts_are_bounded_without_exporting_ids_or_images(tmp_path, monkeypatch):
    app, expected, artifacts = gui_discovery_fixture(tmp_path)
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [22])
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", lambda: set(range(65536)))
    monkeypatch.setattr(windows_app, "_process_image", lambda pid: expected)
    assert app._wait_for_gui(timeout=0) == 22
    text = (artifacts / "gui-gui-discovery.json").read_text()
    report = json.loads(text)
    assert report["visible_count"] == 65535
    assert report["counts_truncated"] is True
    assert len(text) < 1024
    assert str(tmp_path) not in text
    assert not any("pid" in field or "path" in field for field in report)
    assert all(type(value) in {str, bool, int} for value in report.values())


def test_gui_discovery_diagnostic_storage_failure_preserves_original_denial(tmp_path, monkeypatch):
    app, expected, artifacts = gui_discovery_fixture(tmp_path)
    denied = PermissionError("private-query-error")
    denied.winerror = 5

    def image(pid):
        raise denied

    def no_storage(*args):
        raise OSError("private-storage-error")

    app.session = SimpleNamespace(record=no_storage)
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [22])
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", lambda: {22})
    monkeypatch.setattr(windows_app, "_process_image", image)
    with pytest.raises(PermissionError) as caught:
        app._wait_for_gui(timeout=0)
    assert caught.value is denied
    assert app.gui_discovery["image_query_failed"] is True


def test_gui_discovery_inventory_failure_does_not_reuse_prior_snapshot_as_current(
    tmp_path, monkeypatch
):
    app, expected, artifacts = gui_discovery_fixture(tmp_path)
    calls = []
    denied = OSError("private-later-inventory-error")
    denied.winerror = 5

    def owned(job):
        calls.append(True)
        if len(calls) > 1:
            raise denied
        return [22]

    monkeypatch.setattr(windows_app, "_job_process_ids", owned)
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", lambda: set())
    with pytest.raises(OSError) as caught:
        app._wait_for_gui(timeout=1)
    assert caught.value is denied
    report = json.loads((artifacts / "gui-gui-discovery.json").read_text())
    assert report["attempt_count"] == 2
    assert report["owned_observed"] is report["visible_observed"] is False
    assert report["owned_count"] == report["visible_count"] == report["visible_owned_count"] == 0
    assert report["image_query_failed"] is False


def test_public_launch_gui_discovery_fails_without_owned_window(tmp_path, monkeypatch):
    """Window/job inventories require Windows APIs; the selection remains real."""
    executable = tmp_path / "app/ChatGPT.exe"
    executable.parent.mkdir()
    executable.touch()
    app = object.__new__(windows_app.WindowsApp)
    app.package_root = tmp_path
    app.executable = str(executable)
    app.proc = SimpleNamespace(poll=lambda: None, pid=11)
    app.job = object()
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [11])
    monkeypatch.setattr(windows_app, "_process_image", lambda pid: tmp_path / "ug.exe")
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", lambda: {22})
    with pytest.raises(AssertionError, match="one owned Desktop GUI"):
        app._wait_for_gui(timeout=0)


@pytest.mark.parametrize(
    "public_launcher, failure", [(False, None), (True, None), (True, "gui"), (True, "uia")]
)
def test_launch_targets_actual_gui_and_preserves_direct_arguments(
    tmp_path, monkeypatch, public_launcher, failure
):
    """Replace native process/window/UIA boundaries, preserving WindowsApp launch orchestration."""
    executable = tmp_path / "app/ChatGPT.exe"
    executable.parent.mkdir()
    executable.touch()
    evidence, launches, uia_starts, stopped = {}, [], [], []
    process = SimpleNamespace(pid=11, returncode=0, poll=lambda: None, stdout=io.StringIO(""))

    class Job:
        def popen(self, args, **options):
            launches.append((args, options))
            return process

        def close(self):
            stopped.append("job")

    class UIA:
        stderr_output = ""
        last_metrics = {}
        last_diagnostics = {}

        def __init__(self, args):
            uia_starts.append(args)
            if failure == "uia":
                raise OSError("UIA launch failed")

        def request(self, *args):
            return ""

        def close(self):
            stopped.append("uia")

    session = SimpleNamespace(
        home=tmp_path / "home",
        artifacts=tmp_path / "artifacts",
        env={},
        record=lambda name, value: evidence.update({name: value}),
        redact=lambda text: text,
    )
    session.home.mkdir()
    session.artifacts.mkdir()
    monkeypatch.setattr(
        windows_app, "_installed_package", lambda package: ("pinned", str(tmp_path))
    )
    monkeypatch.setattr(windows_app, "WindowsJob", Job)
    monkeypatch.setattr(windows_app, "WindowsUIAProcess", UIA)
    monkeypatch.setattr(
        windows_app, "_windows_machine_provisioning", lambda home: {"status": "unobserved"}
    )
    monkeypatch.setattr(windows_app, "stop_process", lambda proc: stopped.append("launcher"))
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [11, 22])

    def process_image(pid):
        if failure == "gui":
            raise OSError("GUI inventory failed")
        return executable if pid == 22 else tmp_path / "ug.exe"

    monkeypatch.setattr(windows_app, "_process_image", process_image)
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", lambda: {22})
    monkeypatch.setattr(windows_app, "os", SimpleNamespace(name="nt", environ={}))
    launcher = [
        str(tmp_path / "ug.exe"),
        "chatgpt-desktop",
        "--native-cli",
        str(tmp_path / "codex.exe"),
        "--app",
    ]
    app = windows_app.WindowsApp(
        session,
        "OpenAI.Codex",
        "app/ChatGPT.exe",
        "commands",
        launcher=launcher if public_launcher else None,
    )
    if failure:
        with pytest.raises(OSError, match="failed"):
            app.__enter__()
        assert not app.reader.is_alive()
        assert process.stdout.closed
    else:
        with app:
            assert app.gui_pid == (22 if public_launcher else 11)
            assert uia_starts[0][-1] == str(app.gui_pid)
    assert launches[0][0] == (
        [*launcher, str(executable)]
        if public_launcher
        else [str(executable), "--force-renderer-accessibility"]
    )
    assert "CODEX_CLI_PATH" not in launches[0][1]["env"]
    assert "UG_CODEX_DESKTOP_NATIVE_CLI" not in launches[0][1]["env"]
    assert stopped == (["launcher", "job"] if failure else ["uia", "launcher", "job"])


def test_adapter_binding_uses_only_job_members_with_session_dispatch(tmp_path, monkeypatch):
    """Job enumeration is native; files and frozen-schema reader remain real."""
    logs = tmp_path / ".ucode/codex-desktop"
    logs.mkdir(parents=True)
    for pid, mode in ((11, "session"), (22, "passthrough"), (99, "session")):
        (logs / f"adapter-{pid}.log").write_text(
            "UG_CODEX_DESKTOP_ADAPTER "
            + json.dumps({"event": "dispatch", "sequence": 1, "mode": mode})
            + "\n"
        )
    app = object.__new__(windows_app.WindowsApp)
    app.session = SimpleNamespace(home=tmp_path, record=lambda *args: None)
    app.name = "commands"
    app.job = object()
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [11, 22])
    assert app.adapter_process_ids() == {11}
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [22])
    with pytest.raises(AssertionError, match="No owned"):
        app.adapter_process_ids()


def public_runtime_module_fixture():
    return (
        "{7103(e,t,r){var f=r(29805),P=r(8892);},"
        '29805(e,t,r){"use strict";r.d(t,{WD:()=>publicSelector,_4:()=>publicCore,l2:()=>publicPrepare});publicSelectorBody();},'
        '8892(e,t,r){"use strict";r.d(t,{C:()=>publicGetter});publicGetterBody();}}'
    )


def test_pinned_module_capture_matches_factory_layout_with_bounded_forward_context(tmp_path):
    resources = tmp_path / "app/resources"
    resources.mkdir(parents=True)
    code = (
        "outside-prefix;CODEX_CLI_PATH;CODEX_WINDOWS_REGISTERED_CORE;"
        "codexWindowsAppContainedCore;"
        + public_runtime_module_fixture()
        + " " * 40000
        + "outside-context-suffix"
    )
    (resources / "app.asar").write_text(code)
    evidence = windows_bundled_executable_selection(tmp_path)
    references = evidence["sources"][0]["references"]
    assert references[0]["variable"] == "CODEX_CLI_PATH"
    modules = [
        reference
        for reference in references
        if reference.get("reference_kind") == "public_module_observation"
    ]
    assert {reference["module_id"] for reference in modules} == {29805, 8892}
    for reference in modules:
        signature = f"{reference['module_id']}(e,t,r){{"
        assert reference["definition_signature"] == signature
        assert reference["offset"] == code.index(signature)
        assert reference["context"].startswith(signature)
        assert len(reference["context"]) <= 32768 + len(signature)
        assert "outside-prefix" not in reference["context"]
        assert "outside-context-suffix" not in reference["context"]
        assert reference["context_truncated"] is True
        assert reference["definitions_resolved"] is False
    assert "publicSelectorBody()" in modules[0]["context"]
    assert "publicGetterBody()" in modules[1]["context"]
    assert evidence["module_capture"]["captured_modules"] == [8892, 29805]
    assert evidence["module_capture"]["uncaptured_modules"] == []
    assert evidence["module_capture"]["status"] == "unresolved"
    assert evidence["public_build_flag"]["status"] == "unresolved"
    assert str(tmp_path) not in json.dumps(evidence)
    default = bundled_executable_selection(tmp_path, resources=resources)
    assert len(default["sources"][0]["references"]) == 1
    assert "module_capture" not in default


@pytest.mark.parametrize("layout", ["calls", "other-modules", "near-ids", "invalid-arguments"])
def test_pinned_module_capture_does_not_treat_imports_or_other_ids_as_definitions(tmp_path, layout):
    source = {
        "calls": "function load(r){return [r(29805),r(8892)]}",
        "other-modules": "{7103(e,t,r){},9999(e,t,r){}}",
        "near-ids": "{129805(e,t,r){},88920(e,t,r){}}",
        "invalid-arguments": "{29805(e,t+r){},8892(...args){}}",
    }[layout]
    resources = tmp_path / "app/resources"
    resources.mkdir(parents=True)
    (resources / "app.asar").write_text(source)
    evidence = windows_bundled_executable_selection(tmp_path)
    assert evidence["module_capture"]["captured_modules"] == []
    assert evidence["module_capture"]["uncaptured_modules"] == [8892, 29805]
    assert evidence["module_capture"]["status"] == "unresolved"


def test_pinned_modules_never_displace_cli_runtime_references(tmp_path):
    resources = tmp_path / "app/resources"
    resources.mkdir(parents=True)
    names = (
        "CODEX_CLI_PATH",
        "CODEX_APP_SERVER_PATH",
        "CODEX_APP_SERVER_EXECUTABLE",
        "CODEX_APP_RUNTIME_CLI_PATH",
    )
    (resources / "app.asar").write_text(
        public_runtime_module_fixture() + ";" + ";".join(name for name in names for _ in range(4))
    )
    before = bundled_executable_selection(tmp_path, resources=resources)
    evidence = windows_bundled_executable_selection(tmp_path)
    assert evidence["sources"][0]["references"] == before["sources"][0]["references"]
    assert evidence["sources"][0]["module_definitions_omitted"] is True
    assert evidence["module_capture"]["captured_modules"] == []
    assert evidence["module_capture"]["uncaptured_modules"] == [8892, 29805]
    assert evidence["module_capture"]["truncated"] is True


def test_pinned_definitions_take_remaining_slots_before_broad_semantic_context(tmp_path):
    resources = tmp_path / "app/resources"
    resources.mkdir(parents=True)
    environment = ";".join(
        name for name in ("CODEX_CLI_PATH", "CODEX_APP_RUNTIME_CLI_PATH") for _ in range(4)
    )
    semantics = "CODEX_WINDOWS_REGISTERED_CORE;codexWindowsAppContainedCore;" * 4
    (resources / "app.asar").write_text(
        environment + ";" + semantics + public_runtime_module_fixture()
    )
    evidence = windows_bundled_executable_selection(tmp_path)
    references = evidence["sources"][0]["references"]
    assert len(references) == 16
    assert all("reference_kind" not in reference for reference in references[:8])
    assert {reference["module_id"] for reference in references[8:10]} == {29805, 8892}
    assert all(reference["reference_kind"] == "semantic" for reference in references[10:])
    assert evidence["sources"][0]["semantic_references_omitted"] is True


def test_pinned_module_observation_keeps_per_definition_and_source_caps(tmp_path):
    resources = tmp_path / "app/resources"
    resources.mkdir(parents=True)
    for index in range(17):
        (resources / f"source-{index:02}.js").write_text(public_runtime_module_fixture() * 5)
    evidence = windows_bundled_executable_selection(tmp_path)
    assert len(evidence["sources"]) == 16
    assert evidence["source_limit_reached"] is True
    for source in evidence["sources"]:
        assert len(source["references"]) == 8
        assert source["module_definitions_omitted"] is True
    assert evidence["module_capture"]["status"] == "unresolved"
    assert evidence["module_capture"]["truncated"] is True
