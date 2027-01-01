"""Bounded literal evidence from real packaged public files, never runtime state."""

import json
import os
from pathlib import Path

import pytest

from tests.integration.utils.codex_handoff import bundled_plugin_lifecycle

METHODS = ["plugin/install", "plugin/installed"]
BYTE_LIMIT = 256 * 1024 * 1024


def resources_for(tmp_path):
    bundle = tmp_path / "Desktop.app"
    resources = bundle / "Contents/Resources"
    resources.mkdir(parents=True)
    return bundle, resources


@pytest.mark.parametrize("method", METHODS, ids=["install", "installed"])
@pytest.mark.parametrize("quote", ['"', "'"], ids=["double", "single"])
def test_exact_public_literals_have_utf8_byte_offsets_and_remain_unresolved(
    tmp_path, method, quote
):
    bundle, resources = resources_for(tmp_path)
    prefix = "// public π and 😀\nconst method = ".encode()
    literal = f"{quote}{method}{quote}".encode()
    (resources / "app.asar").write_bytes(prefix + literal + b";")

    report = bundled_plugin_lifecycle(bundle)
    source = report["sources"][0]
    [reference] = source["references"]

    assert source["path"] == "app.asar"
    assert source["literal_counts"] == {name: int(name == method) for name in METHODS}
    assert reference["anchor"] == method
    assert reference["offset"] == len(prefix) + 1
    assert reference["context_start"] == 0
    assert reference["context_bytes"] == len(prefix + literal + b";")
    assert reference["reference_kind"] == "public_plugin_rpc_literal"
    assert literal.decode() in reference["context"]
    assert reference["definitions_resolved"] is False
    assert report["status"] == "unresolved"
    assert report["definitions_resolved"] is False
    assert report["unresolved_anchors"] == METHODS
    assert report["captured_anchors"] == [method]
    assert "ready" not in report


def test_prefixes_mismatched_quotes_escaped_and_unquoted_lookalikes_do_not_match(tmp_path):
    bundle, resources = resources_for(tmp_path)
    (resources / "transport.js").write_bytes(
        b"\n".join(
            [
                b'"plugin/installer"',
                b"'plugin/installed-extra'",
                b'"plugin/install/extra"',
                b"'plugin/installed/extra'",
                b'"xplugin/install"',
                b"'plugin/install\"",
                b"\"plugin/installed'",
                b'\\"plugin/install\\"',
                b'"plugin\\/install"',
                b"`plugin/install`",
                b"plugin/installed",
                b"process.env.CODEX_CLI_PATH",
            ]
        )
    )

    report = bundled_plugin_lifecycle(bundle)

    assert report["sources"][0]["references"] == []
    assert report["sources"][0]["literal_counts"] == dict.fromkeys(METHODS, 0)
    assert report["uncaptured_anchors"] == METHODS
    assert report["status"] == "unresolved"


def test_installed_does_not_also_count_as_install(tmp_path):
    bundle, resources = resources_for(tmp_path)
    (resources / "app.asar").write_text('transport("plugin/installed")')

    source = bundled_plugin_lifecycle(bundle)["sources"][0]

    assert source["literal_counts"] == {"plugin/install": 0, "plugin/installed": 1}
    assert [ref["anchor"] for ref in source["references"]] == ["plugin/installed"]


def test_busy_install_anchor_cannot_starve_installed_anchor(tmp_path):
    bundle, resources = resources_for(tmp_path)
    (resources / "app.asar").write_text('"plugin/install";' * 100 + "'plugin/installed';" * 9)

    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]

    assert len(source["references"]) == 16
    assert [ref["anchor"] for ref in source["references"]].count("plugin/install") == 8
    assert [ref["anchor"] for ref in source["references"]].count("plugin/installed") == 8
    assert source["literal_counts"] == {"plugin/install": 100, "plugin/installed": 9}
    assert source["references_omitted"] is True
    assert report["truncated"] is True
    assert report["captured_anchors"] == METHODS
    assert report["unresolved_anchors"] == METHODS


def test_contexts_are_bounded_around_public_literal_without_binding_inference(tmp_path):
    bundle, resources = resources_for(tmp_path)
    literal = b"'plugin/install'"
    (resources / "app.asar").write_bytes(b"a" * 20000 + literal + b"b" * 20000)

    report = bundled_plugin_lifecycle(bundle)
    [reference] = report["sources"][0]["references"]

    assert reference["offset"] == 20001
    assert reference["context_start"] == 20000 - 16384
    assert reference["context_bytes"] == 32768 + len(literal)
    assert len(reference["context"]) == reference["context_bytes"]
    assert reference["context_truncated"] is True
    assert report["truncated"] is True
    assert report["status"] == "unresolved"


def test_source_limit_and_public_resource_scope_use_real_files(tmp_path, monkeypatch):
    bundle, resources = resources_for(tmp_path)
    for index in range(17):
        (resources / f"public-{index:02}.asar").write_text('"plugin/install"')
    (resources / "user.json").write_text('"plugin/installed" private-config')
    unrelated = resources / "user-data"
    unrelated.mkdir()
    (unrelated / "private.js").write_text('"plugin/installed" private-user')

    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        assert path.name not in {"public-16.asar", "user.json", "private.js"}
        return original_open(path, *args, **kwargs)

    # Counted metadata entries may exceed the source budget; their content must not be read.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", guarded_open)
        report = bundled_plugin_lifecycle(bundle)

    assert len(report["sources"]) == 16
    assert report["sources"][0]["path"] == "public-00.asar"
    assert report["sources"][-1]["path"] == "public-15.asar"
    assert report["source_limit_reached"] is True
    assert report["truncated"] is True
    assert "private-" not in json.dumps(report)


def test_real_resource_inventory_stops_at_entry_budget(tmp_path):
    bundle, resources = resources_for(tmp_path)
    for index in range(20_001):
        (resources / f"asset-{index:05}.txt").touch()

    report = bundled_plugin_lifecycle(bundle)

    assert report["discovery_truncated"] is True
    assert report["truncated"] is True
    assert report["sources"] == []
    assert report["uncaptured_anchors"] == METHODS
    assert report["status"] == "unresolved"


def test_nested_packaged_javascript_and_windows_resources_are_supported(tmp_path):
    package = tmp_path / "package"
    resources = package / "app/resources"
    nested = resources / "app/assets"
    nested.mkdir(parents=True)
    (nested / "plugin.js").write_text("send('plugin/install')")
    (resources / "transport.js").write_text("send('plugin/installed')")

    report = bundled_plugin_lifecycle(package, resources=resources)

    assert [source["path"] for source in report["sources"]] == [
        "transport.js",
        "app/assets/plugin.js",
    ]
    assert report["captured_anchors"] == METHODS
    assert report["status"] == "unresolved"


def test_real_sparse_file_enforces_byte_budget_and_does_not_read_next_source(tmp_path, monkeypatch):
    bundle, resources = resources_for(tmp_path)
    first = resources / "app.asar"
    with first.open("wb") as stream:
        stream.write(b'"plugin/install"')
        stream.seek(BYTE_LIMIT - 4)
        stream.write(b"'plugin/installed'")
    second = resources / "next.js"
    second.write_text('"plugin/installed" private-beyond-budget')
    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        assert path != second, "A source past the shared byte budget must not be opened"
        return original_open(path, *args, **kwargs)

    # Observe actual reads without replacing the reader or its limits.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", guarded_open)
        report = bundled_plugin_lifecycle(bundle)

    assert sum(source["bytes_scanned"] for source in report["sources"]) == BYTE_LIMIT
    assert report["sources"][0]["byte_limit_reached"] is True
    assert report["sources"][1]["read_status"] == "byte_budget"
    assert report["captured_anchors"] == ["plugin/install"]
    assert report["uncaptured_anchors"] == ["plugin/installed"]
    assert report["truncated"] is True
    assert "private-beyond-budget" not in json.dumps(report)


@pytest.mark.parametrize("empty_file", [False, True], ids=["missing", "empty"])
def test_missing_and_empty_public_sources_remain_unresolved(tmp_path, empty_file):
    bundle = tmp_path / "Desktop.app"
    if empty_file:
        resources = bundle / "Contents/Resources"
        resources.mkdir(parents=True)
        (resources / "empty.js").touch()

    report = bundled_plugin_lifecycle(bundle)

    assert report["status"] == "unresolved"
    assert report["uncaptured_anchors"] == METHODS
    assert report["definitions_resolved"] is False
    if empty_file:
        assert report["sources"][0]["bytes_scanned"] == 0
    else:
        assert report["resource_status"] == "missing"
        assert report["sources"] == []


def test_external_resources_are_rejected_without_opening_files(tmp_path, monkeypatch):
    bundle, _ = resources_for(tmp_path)
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "private.js").write_text('"plugin/install" private-external')

    def refuse_open(*_args, **_kwargs):
        raise AssertionError("External source was opened")

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", refuse_open)
        report = bundled_plugin_lifecycle(bundle, resources=outside)

    assert report["resource_status"] == "outside_bundle"
    assert report["sources"] == []
    assert "private-external" not in json.dumps(report)


@pytest.mark.parametrize(
    "boundary",
    ["not-directory", "parent-escape"]
    + (["bundle-link", "ancestor-link", "resource-link"] if os.name != "nt" else []),
)
def test_resource_root_layers_fail_closed_without_source_reads(tmp_path, monkeypatch, boundary):
    bundle = tmp_path / "Desktop.app"
    bundle.mkdir()
    resources = bundle / "Contents/Resources"
    expected_status = "linked"
    if boundary == "not-directory":
        resources.parent.mkdir()
        resources.write_text('"plugin/install" private-not-directory')
        expected_status = "not_directory"
    elif boundary == "parent-escape":
        resources = bundle / ".." / "private"
        expected_status = "outside_bundle"
    elif boundary == "bundle-link":
        link = tmp_path / "linked.app"
        link.symlink_to(bundle, target_is_directory=True)
        bundle = link
        resources = bundle / "Contents/Resources"
    elif boundary == "ancestor-link":
        (bundle / "Contents").symlink_to(tmp_path, target_is_directory=True)
    else:
        resources.parent.mkdir()
        resources.symlink_to(tmp_path, target_is_directory=True)

    def refuse_open(*_args, **_kwargs):
        raise AssertionError("A rejected resource layer was opened")

    with monkeypatch.context() as boundary_io:
        boundary_io.setattr(Path, "open", refuse_open)
        report = bundled_plugin_lifecycle(bundle, resources=resources)

    assert report["resource_status"] == expected_status
    assert report["status"] == "unresolved"
    assert report["sources"] == []


@pytest.mark.parametrize("links", [False, True] if os.name != "nt" else [False])
def test_nonfiles_and_linked_public_paths_are_not_read(tmp_path, monkeypatch, links):
    bundle, resources = resources_for(tmp_path)
    (resources / "directory.js").mkdir()
    if links:
        outside = tmp_path / "private.js"
        outside.write_text('"plugin/install" private-linked')
        inside = resources / "data.txt"
        inside.write_text('"plugin/installed" private-linked')
        (resources / "external.asar").symlink_to(outside)
        (resources / "internal.js").symlink_to(inside)
        (resources / "app").symlink_to(tmp_path, target_is_directory=True)

    def refuse_open(*_args, **_kwargs):
        raise AssertionError("A nonpublic or linked source was opened")

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", refuse_open)
        report = bundled_plugin_lifecycle(bundle)

    assert report["sources"] == []
    assert report["linked_entries_skipped"] == (3 if links else 0)
    assert "private-linked" not in json.dumps(report)


def test_unreadable_public_source_has_fixed_status_without_error_text(tmp_path, monkeypatch):
    bundle, resources = resources_for(tmp_path)
    source = resources / "app.asar"
    source.write_text('"plugin/install"')

    def denied(*_args, **_kwargs):
        raise PermissionError("private-native-error")

    # Permissions are not reliably enforceable against elevated Windows test users.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", denied)
        report = bundled_plugin_lifecycle(bundle)

    assert report["sources"][0]["read_status"] == "unreadable"
    assert report["truncated"] is True
    assert report["status"] == "unresolved"
    assert "private-native-error" not in json.dumps(report)


PUBLIC_FACTORIES = (
    b"var factories={P27Z(e,t,n){n.d(t,{ChatGptOnboardingContent:()=>a})},"
    b"fGFs(e,t,n){n.d(t,{w:()=>r})}};"
)
MODULES = ["P27Z", "fGFs"]


def test_two_public_definitions_fit_after_fourteen_rpc_observations_without_extra_opens(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    source = resources / "app.asar"
    source.write_bytes(b'"plugin/install";' * 6 + b"'plugin/installed';" * 8 + PUBLIC_FACTORIES)
    original_open = Path.open
    opened = []

    def observed_open(path, *args, **kwargs):
        assert path == source
        opened.append(path)
        return original_open(path, *args, **kwargs)

    # Observe real opens so the additional scan cannot reopen or read another file.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observed_open)
        report = bundled_plugin_lifecycle(bundle)

    [result] = report["sources"]
    assert opened == [source]
    assert len(result["references"]) == 14
    assert result["literal_counts"] == {"plugin/install": 6, "plugin/installed": 8}
    assert len(result["module_observations"]) == 2
    assert len(result["references"]) + len(result["module_observations"]) == 16
    assert [item["module_id"] for item in result["module_observations"]] == MODULES
    assert report["module_capture"]["definition_counts"] == dict.fromkeys(MODULES, 1)
    assert report["module_capture"]["captured_modules"] == MODULES
    assert report["module_capture"]["omitted_definition_counts"] == dict.fromkeys(MODULES, 0)
    assert report["module_capture"]["status"] == "unresolved"
    assert report["module_capture"]["definitions_resolved"] is False
    assert all(item["definitions_resolved"] is False for item in result["module_observations"])
    assert report["status"] == "unresolved"


def test_full_rpc_budget_leaves_both_definitions_explicitly_uncaptured(tmp_path):
    bundle, resources = resources_for(tmp_path)
    (resources / "app.asar").write_bytes(
        b'"plugin/install";' * 8 + b'"plugin/installed";' * 8 + PUBLIC_FACTORIES
    )

    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]

    assert len(source["references"]) == 16
    assert source["literal_counts"] == dict.fromkeys(METHODS, 8)
    assert source["module_observations"] == []
    assert source["module_capture"]["definition_counts"] == dict.fromkeys(MODULES, 1)
    assert source["module_capture"]["budget_omitted_modules"] == MODULES
    assert source["module_capture"]["omitted_definition_counts"] == dict.fromkeys(MODULES, 1)
    assert source["module_capture"]["scan_complete"] is True
    assert report["module_capture"]["captured_modules"] == []
    assert report["module_capture"]["uncaptured_modules"] == MODULES
    assert report["module_capture"]["budget_omitted_modules"] == MODULES
    assert report["module_capture"]["truncated"] is True
    assert report["definitions_resolved"] is False


def test_factory_definitions_reject_imports_calls_near_ids_and_other_headers(tmp_path):
    bundle, resources = resources_for(tmp_path)
    (resources / "app.asar").write_bytes(
        b'var a=n("P27Z"),b=n("fGFs");n.bind(n,"P27Z");'
        b"P27Z(e,t,n);fGFs(e,t,n);"
        b"var bad={XP27Z(e,t,n){},fGFsExtra(e,t,n){},"
        b"P27Z(e,t){},fGFs(a,b,c){},P27Z(e,t,n)=>{},"
        b'"P27Z"(e,t,n){},fGFs(e,t,n) {}};'
        b"obj.P27Z(e,t,n){};function fGFs(e,t,n){}"
    )

    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]

    assert source["module_observations"] == []
    assert source["module_capture"]["definition_counts"] == dict.fromkeys(MODULES, 0)
    assert source["module_capture"]["absent_in_scanned_bytes"] == MODULES
    assert report["module_capture"]["uncaptured_modules"] == MODULES
    assert report["module_capture"]["scan_complete"] is True
    assert report["status"] == "unresolved"


@pytest.mark.parametrize("layout", ["same-source", "different-sources"])
def test_duplicate_factories_are_explicit_and_never_resolve_a_binding(tmp_path, layout):
    bundle, resources = resources_for(tmp_path)
    first = b"var factories={P27Z(e,t,n){n.d(t,{a:()=>1})}};"
    second = b"var factories={P27Z(e,t,n){n.d(t,{b:()=>2})}};"
    (resources / "first.js").write_bytes(first + (second if layout == "same-source" else b""))
    if layout == "different-sources":
        (resources / "second.js").write_bytes(second)

    report = bundled_plugin_lifecycle(bundle)
    capture = report["module_capture"]

    assert capture["definition_counts"] == {"P27Z": 2, "fGFs": 0}
    assert capture["duplicate_modules"] == ["P27Z"]
    assert capture["absent_in_scanned_bytes"] == ["fGFs"]
    assert capture["status"] == "unresolved"
    assert capture["definitions_resolved"] is False
    if layout == "same-source":
        assert report["sources"][0]["module_observations"] == []
        assert capture["omitted_definition_counts"] == {"P27Z": 2, "fGFs": 0}
    else:
        assert [len(source["module_observations"]) for source in report["sources"]] == [1, 1]
        assert all(
            item["definitions_resolved"] is False
            for source in report["sources"]
            for item in source["module_observations"]
        )


@pytest.mark.parametrize("state", ["missing", "empty", "no-definition"])
def test_unavailable_or_absent_factories_stay_unresolved(tmp_path, state):
    bundle = tmp_path / "Desktop.app"
    if state != "missing":
        bundle, resources = resources_for(tmp_path)
        (resources / "app.asar").write_bytes(b"" if state == "empty" else b"const value=0;")

    report = bundled_plugin_lifecycle(bundle)
    capture = report["module_capture"]

    assert capture["definition_counts"] == dict.fromkeys(MODULES, 0)
    assert capture["captured_modules"] == []
    assert capture["uncaptured_modules"] == MODULES
    assert capture["scan_performed"] is (state != "missing")
    assert capture["scan_complete"] is (state != "missing")
    assert capture["absent_in_scanned_bytes"] == ([] if state == "missing" else MODULES)
    assert capture["definitions_resolved"] is False
    assert capture["status"] == "unresolved"


def test_factory_context_starts_at_header_has_utf8_byte_offset_and_following_cap(tmp_path):
    bundle, resources = resources_for(tmp_path)
    prefix = "// public π 😀\nvar factories={".encode()
    header = b"P27Z(e,t,n){"
    (resources / "app.asar").write_bytes(prefix + header + b"a" * 40000 + b"}};")

    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    [observation] = source["module_observations"]

    assert observation["module_id"] == "P27Z"
    assert observation["definition_signature"] == header.decode()
    assert observation["reference_kind"] == "public_module_observation"
    assert observation["offset"] == len(prefix)
    assert observation["context_start"] == len(prefix)
    assert observation["context_bytes"] == len(header) + 32768
    assert observation["context"] == (header + b"a" * 32768).decode()
    assert observation["context_truncated"] is True
    assert observation["definitions_resolved"] is False
    assert source["module_capture"]["scan_complete"] is True
    assert report["module_capture"]["truncated"] is True
    assert report["module_capture"]["uncaptured_modules"] == ["fGFs"]


def test_module_scan_uses_actual_shared_byte_budget_and_never_opens_next_source(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    source = resources / "app.asar"
    with source.open("wb") as stream:
        stream.write(b"{P27Z(e,t,n){}};")
        stream.seek(BYTE_LIMIT - 5)
        stream.write(b",fGFs(e,t,n){}};")
    next_source = resources / "next.js"
    next_source.write_bytes(b"{fGFs(e,t,n){}};")
    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        assert path != next_source, "Module scanning must share the original byte budget"
        return original_open(path, *args, **kwargs)

    # Check actual file reads at the budget boundary without replacing the module reader.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", guarded_open)
        report = bundled_plugin_lifecycle(bundle)

    assert sum(source["bytes_scanned"] for source in report["sources"]) == BYTE_LIMIT
    assert report["module_capture"]["definition_counts"] == {"P27Z": 1, "fGFs": 0}
    assert report["module_capture"]["captured_modules"] == ["P27Z"]
    assert report["module_capture"]["uncaptured_modules"] == ["fGFs"]
    assert report["module_capture"]["scan_complete"] is False
    assert report["module_capture"]["truncated"] is True
    assert report["sources"][0]["byte_limit_reached"] is True
    assert report["sources"][1]["module_capture"]["scan_performed"] is False
    assert report["sources"][1]["module_observations"] == []


def test_module_scan_cannot_read_seventeenth_or_nonpublic_source(tmp_path, monkeypatch):
    bundle, resources = resources_for(tmp_path)
    for index in range(17):
        content = b"{fGFs(e,t,n){}};" if index == 0 else b"const value=0;"
        if index == 16:
            content = b"{P27Z(e,t,n){}};"
        (resources / f"public-{index:02}.asar").write_bytes(content)
    (resources / "private.json").write_bytes(b"{P27Z(e,t,n){private_value}};")
    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        assert path.name not in {"public-16.asar", "private.json"}
        return original_open(path, *args, **kwargs)

    # Metadata discovery may see these paths; their content remains outside capture.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", guarded_open)
        report = bundled_plugin_lifecycle(bundle)

    assert len(report["sources"]) == 16
    assert report["source_limit_reached"] is True
    assert report["module_capture"]["definition_counts"] == {"P27Z": 0, "fGFs": 1}
    assert report["module_capture"]["uncaptured_modules"] == ["P27Z"]
    assert report["module_capture"]["scan_complete"] is False
    assert "private_value" not in json.dumps(report)


def canonical_asar(header, payload=b"", *, json_bytes=None):
    raw = (
        json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode()
        if json_bytes is None
        else json_bytes
    )
    padding = b"\0" * (-len(raw) % 4)
    header_payload = len(raw).to_bytes(4, "little", signed=True) + raw + padding
    header_pickle = len(header_payload).to_bytes(4, "little") + header_payload
    return (
        (4).to_bytes(4, "little")
        + len(header_pickle).to_bytes(4, "little")
        + header_pickle
        + payload
    )


def public_loader_body(property_source=b"{525659:'chunk-hash'}", *, rpc_count=14):
    return (
        b"// public source\n"
        + b" " * 20000
        + b'"plugin/install";' * (6 if rpc_count == 14 else 8)
        + b'"plugin/installed";' * 8
        + b"var modules={fGFs(e,t,n){}};var hashes="
        + property_source
        + b";"
    )


def write_loader_asar(resources, body, *, extras=None, filename="app.asar"):
    contents = {**(extras or {}), "public/loader.js": body}
    header = {"files": {}}
    payload = b""
    for name, data in contents.items():
        parent = header
        parts = name.split("/")
        for part in parts[:-1]:
            parent = parent["files"].setdefault(part, {"files": {}})
        parent["files"][parts[-1]] = {"offset": str(len(payload)), "size": len(data)}
        payload += data
    archive = canonical_asar(header, payload)
    path = resources / filename
    path.write_bytes(archive)
    return path, len(archive) - len(body)


@pytest.mark.parametrize(
    "spelling", [b"525659", b"'525659'", b'"525659"'], ids=["decimal", "single", "double"]
)
def test_canonical_asar_observes_only_one_unresolved_chunk_property_in_remaining_slot(
    tmp_path, monkeypatch, spelling
):
    import mmap

    bundle, resources = resources_for(tmp_path)
    body = "// public π 😀\n".encode() + public_loader_body(
        b"{" + spelling + b":'chunk-hash'}"
    ).replace(b" " * 20000, b"")
    path, entry_start = write_loader_asar(
        resources,
        body,
        extras={
            "private.json": b"{525659:'private-sentinel'}",
            "unanchored.js": b"{525659:'unanchored-sentinel'}",
        },
    )
    original_open, original_map = Path.open, mmap.mmap
    opens, maps = [], []

    def observed_open(candidate, *args, **kwargs):
        assert candidate == path
        opens.append(candidate)
        return original_open(candidate, *args, **kwargs)

    def observed_map(*args, **kwargs):
        maps.append(args[1])
        return original_map(*args, **kwargs)

    # Observe real file/mmap boundaries; archive members must never be opened or remapped.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observed_open)
        boundary.setattr(mmap, "mmap", observed_map)
        report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    [candidate] = source["loader_observations"]
    assert opens == [path]
    assert maps == [path.stat().st_size]
    assert source["asar_header"]["status"] == "validated"
    assert source["asar_header"]["excluded_non_js"] == 1
    assert (
        len(source["references"])
        + len(source["module_observations"])
        + len(source["loader_observations"])
        == 16
    )
    assert candidate["offset"] == entry_start + body.index(spelling + b":")
    assert candidate["context_start"] == entry_start
    assert candidate["context"] == body.decode("utf-8")
    assert candidate["context_utf8_lossless"] is True
    assert candidate["context_start"] + candidate["context_bytes"] <= entry_start + len(body)
    assert candidate["context_bytes"] <= 32768 + len(spelling)
    assert candidate["entry"] == {
        "status": "packed_js",
        "relative_path": "public/loader.js",
        "offset": entry_start,
        "size": len(body),
    }
    assert candidate["reference_kind"] == "public_chunk_property_candidate"
    assert candidate["lexical_context_verified"] is False
    assert candidate["mapping_resolved"] is False
    assert "private-sentinel" not in json.dumps(source["loader_observations"])
    assert "unanchored-sentinel" not in json.dumps(source["loader_observations"])
    assert report["loader_capture"]["candidate_count"] == 1
    assert report["loader_capture"]["captured_count"] == 1
    assert report["loader_capture"]["status"] == "unresolved"


def test_full_observation_budget_keeps_loader_candidate_counts_without_context(tmp_path):
    bundle, resources = resources_for(tmp_path)
    write_loader_asar(resources, public_loader_body(rpc_count=16))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert len(source["references"]) == 16
    assert source["loader_observations"] == []
    assert report["loader_capture"]["candidate_count"] == 1
    assert report["loader_capture"]["budget_omitted"] is True
    assert report["loader_capture"]["omitted_candidates"] == 1
    assert report["loader_capture"]["mapping_resolved"] is False


@pytest.mark.parametrize("layout", ["same-entry", "separate-sources"])
def test_multiple_property_candidates_never_choose_first_context(tmp_path, layout):
    bundle, resources = resources_for(tmp_path)
    body = public_loader_body(
        b"{525659:'first',525659:'second'}" if layout == "same-entry" else b"{525659:'first'}"
    )
    write_loader_asar(resources, body)
    if layout == "separate-sources":
        write_loader_asar(resources, public_loader_body(), filename="second.asar")
    report = bundled_plugin_lifecycle(bundle)
    assert report["loader_capture"]["candidate_count"] == 2
    assert report["loader_capture"]["duplicate_candidates"] is True
    assert report["loader_capture"]["captured_count"] == 0
    assert report["loader_capture"]["omitted_candidates"] == 2
    assert all(source["loader_observations"] == [] for source in report["sources"])


def test_property_near_ids_escaped_computed_numeric_forms_and_calls_are_not_candidates(tmp_path):
    bundle, resources = resources_for(tmp_path)
    bad = b"{x525659:0,5256590:0,0525659:0,-525659:0,525659.0:0,5.25659e5:0,0x8055b:0,'525659x':0,\"525659':0,[525659]:0};n.e(525659);"
    write_loader_asar(resources, public_loader_body(bad))
    report = bundled_plugin_lifecycle(bundle)
    assert report["loader_capture"]["candidate_count"] == 0
    assert report["loader_capture"]["absent_in_scanned_ranges"] is True
    assert report["sources"][0]["loader_observations"] == []


@pytest.mark.parametrize(
    "source", [b"'text {525659:0}'", b"/* {525659:0} */"], ids=["string-shaped", "comment-shaped"]
)
def test_property_shaped_text_remains_lexically_unverified(tmp_path, source):
    bundle, resources = resources_for(tmp_path)
    write_loader_asar(resources, public_loader_body(source))
    report = bundled_plugin_lifecycle(bundle)
    [candidate] = report["sources"][0]["loader_observations"]
    assert report["loader_capture"]["candidate_count"] == 1
    assert candidate["lexical_context_verified"] is False
    assert candidate["mapping_resolved"] is False
    assert report["loader_capture"]["status"] == "unresolved"


@pytest.mark.parametrize(
    "kind,reason",
    [
        ("size-pickle", "unsupported_framing"),
        ("header-payload", "unsupported_framing"),
        ("negative-string", "unsupported_framing"),
        ("padding", "unsupported_framing"),
        ("truncated", "header_incomplete"),
        ("utf8", "header_json"),
        ("duplicate-json", "duplicate_json_key"),
        ("nonfinite-json", "header_json"),
        ("header-cap", "header_limit"),
    ],
)
def test_asar_framing_json_and_header_caps_fail_without_candidate_payload(tmp_path, kind, reason):
    bundle, resources = resources_for(tmp_path)
    raw = canonical_asar({"files": {}})
    if kind == "size-pickle":
        raw = b"\x00\x00\x00\x00" + raw[4:]
    elif kind == "header-payload":
        raw = raw[:8] + b"\x00\x00\x00\x00" + raw[12:]
    elif kind == "negative-string":
        raw = raw[:12] + (-1).to_bytes(4, "little", signed=True) + raw[16:]
    elif kind == "padding":
        raw = canonical_asar(None, json_bytes=b'{"files":{}} ')[:-1] + b"x"
    elif kind == "truncated":
        raw = raw[:-1]
    elif kind == "utf8":
        raw = canonical_asar(None, json_bytes=b"\xff")
    elif kind == "duplicate-json":
        raw = canonical_asar(None, json_bytes=b'{"files":{},"files":{}}')
    elif kind == "nonfinite-json":
        raw = canonical_asar(None, json_bytes=b'{"files":{},"value":NaN}')
    else:
        raw = canonical_asar(
            {
                "files": {
                    "a.js": {
                        "offset": "0",
                        "size": 0,
                        "integrity": {
                            "algorithm": "SHA256",
                            "hash": "x" * (8 * 1024 * 1024),
                            "blockSize": 1,
                            "blocks": [],
                        },
                    }
                }
            }
        )
    (resources / "app.asar").write_bytes(raw)
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_header"] == {"status": "unresolved", "reason": reason}
    assert source["loader_observations"] == []
    assert report["loader_capture"]["candidate_count"] is None
    assert report["loader_capture"]["mapping_resolved"] is False


@pytest.mark.parametrize(
    "case,reason",
    [
        ("root-type", "header_schema"),
        ("directory-type", "entry_schema"),
        ("unknown-entry", "entry_schema"),
        ("bool-size", "entry_schema"),
        ("float-size", "entry_schema"),
        ("negative-size", "entry_schema"),
        ("numeric-offset", "entry_offset"),
        ("nondecimal-offset", "entry_offset"),
        ("leading-zero-offset", "entry_offset"),
        ("outside-range", "entry_range"),
        ("bad-executable", "entry_schema"),
        ("bad-unpacked", "entry_schema"),
        ("bad-unpacked-offset", "entry_offset"),
        ("bad-integrity", "entry_schema"),
        ("overlap", "entry_overlap"),
    ],
)
def test_asar_entry_schema_and_ranges_are_validated_before_observation(tmp_path, case, reason):
    bundle, resources = resources_for(tmp_path)
    entry = {"offset": "0", "size": 1}
    header = {"files": {"a.js": entry}}
    if case == "root-type":
        header = []
    elif case == "directory-type":
        header = {"files": []}
    elif case == "unknown-entry":
        entry["unknown"] = True
    elif case == "bool-size":
        entry["size"] = True
    elif case == "float-size":
        entry["size"] = 1.0
    elif case == "negative-size":
        entry["size"] = -1
    elif case == "numeric-offset":
        entry["offset"] = 0
    elif case == "nondecimal-offset":
        entry["offset"] = "1e0"
    elif case == "leading-zero-offset":
        entry["offset"] = "00"
    elif case == "outside-range":
        entry["size"] = 1000
    elif case == "bad-executable":
        entry["executable"] = 1
    elif case == "bad-unpacked":
        entry["unpacked"] = "yes"
    elif case == "bad-unpacked-offset":
        entry.update(unpacked=True, offset=True)
    elif case == "bad-integrity":
        entry["integrity"] = {"algorithm": "SHA256", "hash": "", "blockSize": True, "blocks": []}
    else:
        entry["size"] = 2
        header["files"]["b.js"] = {"offset": "1", "size": 2}
    (resources / "app.asar").write_bytes(
        canonical_asar(header, b"xxx" if case == "overlap" else b"x")
    )
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_header"]["reason"] == reason
    assert source["loader_observations"] == []
    assert report["loader_capture"]["candidate_count"] is None


@pytest.mark.parametrize(
    "member",
    [
        "..",
        ".",
        "/root.js",
        "C:drive.js",
        "\\\\host",
        "x/y.js",
        "x\\y.js",
        "nul\0.js",
        "control\n.js",
        "\ud800.js",
    ],
    ids=[
        "parent",
        "dot",
        "absolute",
        "drive",
        "unc",
        "slash",
        "backslash",
        "nul",
        "control",
        "surrogate",
    ],
)
def test_asar_unsafe_member_paths_are_never_projected(tmp_path, member):
    bundle, resources = resources_for(tmp_path)
    header = {"files": {member: {"offset": "0", "size": 1}}}
    (resources / "app.asar").write_bytes(
        canonical_asar(None, b"x", json_bytes=json.dumps(header).encode())
    )
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_header"]["reason"] == "entry_path"
    assert source["loader_observations"] == []
    assert "relative_path" not in json.dumps(source["asar_header"])


@pytest.mark.parametrize("length", [4096, 4097], ids=["at-path-cap", "over-path-cap"])
def test_asar_member_path_byte_cap_uses_real_header(tmp_path, length):
    bundle, resources = resources_for(tmp_path)
    name = "a" * (length - 3) + ".js"
    (resources / "app.asar").write_bytes(
        canonical_asar({"files": {name: {"offset": "0", "size": 0}}})
    )
    report = bundled_plugin_lifecycle(bundle)
    header = report["sources"][0]["asar_header"]
    assert header["status"] == ("validated" if length == 4096 else "unresolved")
    assert header["reason"] == (None if length == 4096 else "path_limit")


@pytest.mark.parametrize("cap", ["nodes", "depth"])
def test_asar_json_node_and_depth_caps_use_real_nested_header(tmp_path, cap):
    bundle, resources = resources_for(tmp_path)
    if cap == "nodes":
        header = {
            "files": {
                "a.js": {
                    "offset": "0",
                    "size": 0,
                    "integrity": {
                        "algorithm": "SHA256",
                        "hash": "",
                        "blockSize": 1,
                        "blocks": [""] * 262145,
                    },
                }
            }
        }
    else:
        header = {"files": {}}
        node = header
        for _ in range(32):
            node["files"]["d"] = {"files": {}}
            node = node["files"]["d"]
    (resources / "app.asar").write_bytes(canonical_asar(header))
    report = bundled_plugin_lifecycle(bundle)
    assert report["sources"][0]["asar_header"]["reason"] == (
        "node_limit" if cap == "nodes" else "depth_limit"
    )
    assert report["sources"][0]["loader_observations"] == []


def test_asar_excludes_link_unpacked_directory_and_non_js_payloads(tmp_path, monkeypatch):
    bundle, resources = resources_for(tmp_path)
    excluded = b"{525659:'excluded-payload'}"
    body = public_loader_body()
    header = {
        "files": {
            "private.json": {"offset": "0", "size": len(excluded)},
            "link.js": {"link": "../never-open.js"},
            "unpacked.js": {"size": 12, "unpacked": True},
            "unpacked-directory": {
                "unpacked": True,
                "files": {"child.js": {"offset": "0", "size": 12}},
            },
            "loader.js": {"offset": str(len(excluded)), "size": len(body), "executable": False},
        }
    }
    path = resources / "app.asar"
    path.write_bytes(canonical_asar(header, excluded + body))
    original_open = Path.open

    def guarded_open(candidate, *args, **kwargs):
        assert candidate == path
        return original_open(candidate, *args, **kwargs)

    # Excluded archive forms cannot lead to any filesystem member access.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", guarded_open)
        report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_header"]["excluded_links"] == 1
    assert source["asar_header"]["excluded_unpacked"] == 2
    assert source["asar_header"]["excluded_non_js"] == 1
    assert report["loader_capture"]["candidate_count"] == 1
    assert "excluded-payload" not in json.dumps(source["loader_observations"])
    assert "never-open" not in json.dumps(source["asar_header"])


def test_asar_entry_requires_complete_prior_public_context_before_candidate_scan(tmp_path):
    bundle, resources = resources_for(tmp_path)
    write_loader_asar(resources, b"var hashes={525659:'unanchored'}")
    report = bundled_plugin_lifecycle(bundle)
    assert report["sources"][0]["asar_header"]["status"] == "validated"
    assert report["loader_capture"]["candidate_count"] is None
    assert report["sources"][0]["loader_capture"]["reason"] == "no_prior_public_context"


def test_loader_candidate_byte_and_source_limits_reuse_existing_mmap(tmp_path, monkeypatch):
    bundle, resources = resources_for(tmp_path)
    body = public_loader_body(b"{}")
    header = {"files": {"loader.js": {"offset": "0", "size": BYTE_LIMIT + 100}}}
    prefix = canonical_asar(header)
    path = resources / "app.asar"
    with path.open("wb") as stream:
        stream.write(prefix + body)
        stream.seek(BYTE_LIMIT - 3)
        stream.write(b"{525659:'after-prefix'}")
        stream.truncate(len(prefix) + BYTE_LIMIT + 100)
    next_source = resources / "next.js"
    next_source.write_bytes(public_loader_body())
    original_open = Path.open

    def guarded_open(candidate, *args, **kwargs):
        assert candidate != next_source
        return original_open(candidate, *args, **kwargs)

    # The ASAR header and new scan must not reopen an exhausted source budget.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", guarded_open)
        report = bundled_plugin_lifecycle(bundle)
    assert sum(source["bytes_scanned"] for source in report["sources"]) == BYTE_LIMIT
    assert report["loader_capture"]["candidate_count"] == 0
    assert report["loader_capture"]["coverage_complete"] is False
    assert report["sources"][1]["loader_observations"] == []
    assert report["sources"][1]["loader_capture"]["scan_performed"] is False


def test_asar_preflight_retains_declared_overcap_size_without_parsing(tmp_path):
    bundle, resources = resources_for(tmp_path)
    header = {
        "files": {
            "large.js": {
                "offset": "0",
                "size": 0,
                "integrity": {
                    "algorithm": "SHA256",
                    "hash": "x" * (8 * 1024 * 1024),
                    "blockSize": 1,
                    "blocks": [],
                },
            }
        }
    }
    archive = canonical_asar(header)
    (resources / "app.asar").write_bytes(archive)
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_header"] == {"status": "unresolved", "reason": "header_limit"}
    assert source.get("asar_preflight") == {
        "declared_header_bytes": int.from_bytes(archive[4:8], "little"),
        "header_limit_bytes": 8388608,
        "mapped_prefix_bytes": len(archive),
        "header_fits_archive": True,
        "header_fits_mapped_prefix": True,
        "size_pickle_validated": True,
        "canonical_pickle_validated": False,
        "json_parse_attempted": False,
    }
    assert source["loader_observations"] == []
    assert report["loader_capture"]["candidate_count"] is None


@pytest.mark.parametrize(
    "case,reason,stages",
    [
        ("short", "header_incomplete", (False, False, False)),
        ("short-size-pickle", "header_incomplete", (False, False, False)),
        ("raw-fits-bad-pickle", "unsupported_framing", (False, False, False)),
        ("declared-beyond-file", "header_incomplete", (True, False, False)),
        ("max-u32", "unsupported_framing", (False, False, False)),
        ("bad-padding", "unsupported_framing", (True, False, False)),
        ("invalid-utf8", "header_json", (True, True, False)),
        ("invalid-json", "header_json", (True, True, True)),
        ("valid", None, (True, True, True)),
    ],
    ids=[
        "short",
        "short-size-pickle",
        "raw-fits-bad-pickle",
        "declared-beyond-file",
        "max-u32",
        "bad-padding",
        "invalid-utf8",
        "invalid-json",
        "valid",
    ],
)
def test_asar_preflight_reports_raw_fits_separately_from_actual_validation_stages(
    tmp_path, case, reason, stages
):
    bundle, resources = resources_for(tmp_path)
    if case == "short":
        archive = b"\x01\x00\x00\x00"
    elif case == "short-size-pickle":
        archive = (4).to_bytes(4, "little") + (12).to_bytes(4, "little")
    elif case == "raw-fits-bad-pickle":
        archive = (0).to_bytes(4, "little") + (8).to_bytes(4, "little") + b"\0" * 8
    elif case == "declared-beyond-file":
        archive = (4).to_bytes(4, "little") + (32).to_bytes(4, "little") + b"\0" * 8
    elif case == "max-u32":
        archive = (4).to_bytes(4, "little") + (4294967295).to_bytes(4, "little") + b"\0" * 8
    elif case == "bad-padding":
        archive = canonical_asar(None, json_bytes=b'{"files":{}} ')[:-1] + b"x"
    elif case == "invalid-utf8":
        archive = canonical_asar(None, json_bytes=b"\xff")
    elif case == "invalid-json":
        archive = canonical_asar(None, json_bytes=b"{")
    else:
        archive = canonical_asar({"files": {}})
    (resources / "app.asar").write_bytes(archive)

    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    preflight = source["asar_preflight"]
    declared = int.from_bytes(archive[4:8], "little") if len(archive) >= 8 else None
    assert preflight == {
        "declared_header_bytes": declared,
        "header_limit_bytes": 8388608,
        "mapped_prefix_bytes": len(archive),
        "header_fits_archive": 8 + declared <= len(archive) if declared is not None else None,
        "header_fits_mapped_prefix": 8 + declared <= len(archive) if declared is not None else None,
        "size_pickle_validated": stages[0],
        "canonical_pickle_validated": stages[1],
        "json_parse_attempted": stages[2],
    }
    assert declared is None or type(declared) is int and 0 <= declared <= 4294967295
    assert source["asar_header"]["reason"] == reason
    if case == "raw-fits-bad-pickle":
        assert preflight["header_fits_archive"] is True
        assert preflight["size_pickle_validated"] is False


def test_asar_preflight_distinguishes_real_file_bounds_from_short_mapped_prefix(tmp_path):
    import mmap

    from tests.integration.utils.codex_handoff import _plugin_asar_entries

    path = tmp_path / "public.asar"
    archive = canonical_asar({"files": {}})
    path.write_bytes(archive)
    with path.open("rb") as stream, mmap.mmap(stream.fileno(), 16, access=mmap.ACCESS_READ) as data:
        entries, metadata, preflight, _validation, _census, _overlap = _plugin_asar_entries(
            data, path.stat().st_size
        )
    assert entries == []
    assert metadata == {"status": "unresolved", "reason": "header_incomplete"}
    assert preflight["declared_header_bytes"] == int.from_bytes(archive[4:8], "little")
    assert preflight["mapped_prefix_bytes"] == 16
    assert preflight["header_fits_archive"] is True
    assert preflight["header_fits_mapped_prefix"] is False
    assert preflight["size_pickle_validated"] is True
    assert preflight["canonical_pickle_validated"] is False
    assert preflight["json_parse_attempted"] is False


@pytest.mark.parametrize("state", ["unreadable", "byte-budget", "empty", "standalone-js"])
def test_asar_preflight_is_null_when_reader_unopened_or_not_applicable(
    tmp_path, monkeypatch, state
):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    bundle, resources = resources_for(tmp_path)
    path = resources / ("public.js" if state == "standalone-js" else "app.asar")
    path.write_bytes(
        b""
        if state == "empty"
        else public_loader_body()
        if state == "standalone-js"
        else canonical_asar({"files": {}})
    )

    def refuse_open(*_args, **_kwargs):
        raise PermissionError("fixed synthetic unavailable file")

    if state in {"byte-budget", "unreadable"}:
        # Verify the actual OS boundary, including the no-open exhausted-budget path.
        with monkeypatch.context() as boundary:
            boundary.setattr(Path, "open", refuse_open)
            if state == "byte-budget":
                source = _plugin_source_references(resources, path, 0)
            else:
                [source] = bundled_plugin_lifecycle(bundle)["sources"]
        assert source["read_status"] == ("byte_budget" if state == "byte-budget" else "unreadable")
    else:
        [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_preflight"] is None
    assert source["asar_header"] == (
        {"status": "not_applicable"}
        if state == "standalone-js"
        else {"status": "unresolved", "reason": "not_scanned"}
    )


def canonical_asar_with_header_bytes(header_bytes, payload=b""):
    header = {
        "files": {
            "payload.js": {
                "offset": "0",
                "size": len(payload),
                "integrity": {"algorithm": "SHA256", "hash": "", "blockSize": 1, "blocks": []},
            }
        }
    }
    base = canonical_asar(header, payload)
    base_size = int.from_bytes(base[4:8], "little")
    assert header_bytes >= base_size and header_bytes % 4 == 0
    header["files"]["payload.js"]["integrity"]["hash"] = "x" * (header_bytes - base_size)
    archive = canonical_asar(header, payload)
    assert int.from_bytes(archive[4:8], "little") == header_bytes
    return archive


@pytest.mark.parametrize(
    "declared", [5366112, 5336664], ids=["mac-declaration", "windows-declaration"]
)
def test_measured_header_declarations_fit_reviewed_input_policy(tmp_path, declared):
    bundle, resources = resources_for(tmp_path)
    (resources / "app.asar").write_bytes(canonical_asar_with_header_bytes(declared))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_preflight"]["declared_header_bytes"] == declared
    assert source["asar_header"]["status"] == "validated"
    assert source["asar_preflight"]["header_limit_bytes"] == 8388608
    assert source["asar_preflight"]["canonical_pickle_validated"] is True
    assert source["asar_preflight"]["json_parse_attempted"] is True
    assert source["asar_validation"]["census_complete"] is True
    assert source["asar_validation"]["stage"] == "complete"


@pytest.mark.parametrize(
    "header_bytes,accepted",
    [(8388604, True), (8388608, True), (8388612, False)],
    ids=["below-input-cap", "at-input-cap", "above-input-cap"],
)
def test_serialized_header_input_policy_boundary_is_eight_mib(tmp_path, header_bytes, accepted):
    bundle, resources = resources_for(tmp_path)
    (resources / "app.asar").write_bytes(canonical_asar_with_header_bytes(header_bytes))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_preflight"]["declared_header_bytes"] == header_bytes
    assert source["asar_preflight"]["header_limit_bytes"] == 8388608
    assert source["asar_preflight"]["canonical_pickle_validated"] is accepted
    assert source["asar_preflight"]["json_parse_attempted"] is accepted
    assert source["asar_header"]["status"] == ("validated" if accepted else "unresolved")
    assert source["asar_header"]["reason"] == (None if accepted else "header_limit")
    progress = source["asar_validation"]
    assert progress["stage"] == ("complete" if accepted else "framing")
    assert progress["census_complete"] is accepted
    if not accepted:
        assert progress["schema_check"] == "header_input_limit"
        assert progress["json_nodes_seen"] is None
        assert progress["json_frontier_lower_bound"] is None
        assert progress["max_depth_seen"] is None
        assert progress["entries_seen"] is None


def test_completed_asar_validation_reports_exact_small_census_without_entry_details(tmp_path):
    bundle, resources = resources_for(tmp_path)
    (resources / "app.asar").write_bytes(canonical_asar({"files": {}}))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_validation"] == {
        "stage": "complete",
        "json_nodes_seen": 2,
        "json_frontier_lower_bound": 2,
        "max_depth_seen": 1,
        "census_complete": True,
        "entries_seen": 1,
        "entry_kind": None,
        "schema_check": None,
        "unexpected_field_count": None,
    }


def test_json_node_refusal_reports_only_frontier_lower_bound_and_stops_before_entries(tmp_path):
    bundle, resources = resources_for(tmp_path)
    header = {
        "files": {
            "private-entry.js": {
                "offset": "0",
                "size": 0,
                "integrity": {
                    "algorithm": "SHA256",
                    "hash": "",
                    "blockSize": 1,
                    "blocks": ["private-sentinel"] * 262145,
                },
            }
        }
    }
    (resources / "app.asar").write_bytes(canonical_asar(header))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    progress = source["asar_validation"]
    assert source["asar_header"]["reason"] == "node_limit"
    assert progress["stage"] == "tree_budget"
    assert progress["schema_check"] == "json_nodes"
    assert 1 <= progress["json_nodes_seen"] <= 262144
    assert progress["json_frontier_lower_bound"] > 262144
    assert progress["census_complete"] is False
    assert progress["entries_seen"] is None
    assert progress["entry_kind"] is None
    assert "private" not in json.dumps(progress)
    assert report["loader_capture"]["candidate_count"] is None


def test_json_depth_refusal_does_not_inspect_children_past_existing_guard(tmp_path):
    bundle, resources = resources_for(tmp_path)
    header = {"files": {}}
    node = header
    for _ in range(32):
        node["files"]["private-directory"] = {"files": {}}
        node = node["files"]["private-directory"]
    (resources / "app.asar").write_bytes(canonical_asar(header))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    progress = source["asar_validation"]
    assert source["asar_header"]["reason"] == "depth_limit"
    assert progress["stage"] == "tree_budget"
    assert progress["schema_check"] == "json_depth"
    assert progress["max_depth_seen"] == 65
    assert progress["json_frontier_lower_bound"] is None
    assert progress["census_complete"] is False
    assert progress["entries_seen"] is None
    assert "private" not in json.dumps(progress)


@pytest.mark.parametrize(
    "case,reason,check,stage,kind,field_count",
    [
        ("root-extra", "header_schema", "root_fields", "root_schema", None, 1),
        ("file-extra", "entry_schema", "file_fields", "entry_schema", "packed_file", 2),
        ("offset", "entry_offset", "offset_spelling", "entry_schema", "packed_file", None),
        ("overlap", "entry_overlap", "overlap", "ranges", None, None),
    ],
    ids=["root-field-count", "file-field-count", "offset-category", "overlap-category"],
)
def test_schema_progress_uses_fixed_checks_and_counts_without_names_or_values(
    tmp_path, case, reason, check, stage, kind, field_count
):
    bundle, resources = resources_for(tmp_path)
    entry = {"offset": "0", "size": 1}
    header = {"files": {"private-name.js": entry}}
    if case == "root-extra":
        header["private-root-field"] = "private-value"
    elif case == "file-extra":
        entry.update({"private-field-a": "private-value", "private-field-b": "private-value"})
    elif case == "offset":
        entry["offset"] = "1e0"
    else:
        entry["size"] = 2
        header["files"]["private-second.js"] = {"offset": "1", "size": 2}
    (resources / "app.asar").write_bytes(
        canonical_asar(header, b"xxx" if case == "overlap" else b"x")
    )
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    progress = source["asar_validation"]
    assert source["asar_header"]["reason"] == reason
    assert progress["stage"] == stage
    assert progress["schema_check"] == check
    assert progress["entry_kind"] == kind
    assert progress["unexpected_field_count"] == field_count
    assert progress["census_complete"] is True
    assert "private" not in json.dumps(progress)


@pytest.mark.parametrize(
    "case,reason,stage,check,json_attempt",
    [
        ("framing", "unsupported_framing", "framing", "size_pickle", False),
        ("utf8", "header_json", "utf8", "utf8_decode", False),
        ("json", "header_json", "json", "json_parse", True),
        ("duplicate", "duplicate_json_key", "json", "duplicate_json_key", True),
    ],
    ids=["framing", "utf8", "json", "duplicate"],
)
def test_preparse_failures_leave_census_unknown(tmp_path, case, reason, stage, check, json_attempt):
    bundle, resources = resources_for(tmp_path)
    archive = canonical_asar({"files": {}})
    if case == "framing":
        archive = b"\0\0\0\0" + archive[4:]
    elif case == "utf8":
        archive = canonical_asar(None, json_bytes=b"\xff")
    elif case == "json":
        archive = canonical_asar(None, json_bytes=b"{")
    else:
        archive = canonical_asar(None, json_bytes=b'{"files":{},"files":{}}')
    (resources / "app.asar").write_bytes(archive)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    progress = source["asar_validation"]
    assert source["asar_header"]["reason"] == reason
    assert source["asar_preflight"]["json_parse_attempted"] is json_attempt
    assert progress["stage"] == stage
    assert progress["schema_check"] == check
    assert progress["json_nodes_seen"] is None
    assert progress["json_frontier_lower_bound"] is None
    assert progress["max_depth_seen"] is None
    assert progress["entries_seen"] is None
    assert progress["census_complete"] is False


@pytest.mark.parametrize("state", ["empty-asar", "standalone-js", "zero-budget"])
def test_asar_validation_is_null_when_archive_validator_does_not_run(tmp_path, state):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    bundle, resources = resources_for(tmp_path)
    path = resources / ("public.js" if state == "standalone-js" else "app.asar")
    path.write_bytes(
        b""
        if state == "empty-asar"
        else public_loader_body()
        if state == "standalone-js"
        else canonical_asar({"files": {}})
    )
    source = (
        _plugin_source_references(resources, path, 0)
        if state == "zero-budget"
        else bundled_plugin_lifecycle(bundle)["sources"][0]
    )
    assert source["asar_validation"] is None


def test_diagnostic_census_counts_real_rejected_nested_json_from_root_only(tmp_path):
    bundle, resources = resources_for(tmp_path)
    header = {
        "files": {},
        "private-unvalidated-key": [
            {"private-a": [1, 2], "private-b": "private-sentinel"} for _ in range(52429)
        ],
    }
    (resources / "app.asar").write_bytes(canonical_asar(header))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    census = source["asar_diagnostic_census"]
    assert census["complete"] is True
    assert census["total_json_nodes"] == 262148
    assert census["visits"] == 262148
    assert census["max_depth_seen"] == 4
    assert census["stop_reason"] == "complete"
    assert source["asar_header"] == {"status": "unresolved", "reason": "node_limit"}
    assert source["asar_validation"]["census_complete"] is False
    assert source["asar_validation"]["entries_seen"] is None
    assert source["loader_capture"]["candidate_count"] is None
    assert source["loader_capture"]["captured_count"] == 0
    assert source["loader_observations"] == []
    assert report["asar_diagnostic_census_budget"] == {"visit_limit": 8388608, "visits": 262148}
    assert "private" not in json.dumps(report)


def diagnostic_source_for(tmp_path, header, visit_limit, *, already_visited=0):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    _bundle, resources = resources_for(tmp_path)
    path = resources / "app.asar"
    archive = canonical_asar(header)
    path.write_bytes(archive)
    budget = {"visit_limit": visit_limit, "visits": already_visited}
    source = _plugin_source_references(resources, path, len(archive), census_budget=budget)
    return source, budget, int.from_bytes(archive[12:16], "little", signed=True)


@pytest.mark.parametrize(
    "allowance", [0, 262147, 262148, 262149], ids=["zero", "short", "exact", "spare"]
)
def test_diagnostic_census_exact_work_boundary_uses_known_remaining_children(tmp_path, allowance):
    header = {"files": {}, "unvalidated": [0] * 262145}
    source, budget, _json_bytes = diagnostic_source_for(
        tmp_path, header, allowance + 137, already_visited=137
    )
    complete = allowance >= 262148
    assert source["asar_diagnostic_census"] == {
        "visit_budget": allowance,
        "visits": min(allowance, 262148),
        "stop_reason": "complete" if complete else "visit_limit",
        "complete": complete,
        "total_json_nodes": 262148 if complete else None,
        "max_depth_seen": 2 if allowance else None,
    }
    assert budget == {"visit_limit": allowance + 137, "visits": 137 + min(allowance, 262148)}
    assert source["asar_header"] == {"status": "unresolved", "reason": "node_limit"}
    assert source["asar_validation"]["census_complete"] is False
    assert source["asar_validation"]["entries_seen"] is None
    assert source["loader_capture"]["candidate_count"] is None
    assert source["loader_observations"] == []


def test_diagnostic_census_pass_allowance_is_bounded_by_validated_json_byte_length(tmp_path):
    header = {"files": {}, "unvalidated": [0] * 262145}
    source, budget, json_bytes = diagnostic_source_for(tmp_path, header, 8388608)
    census = source["asar_diagnostic_census"]
    assert census["visit_budget"] == json_bytes
    assert 262148 < json_bytes < 8388608
    assert census["visits"] == census["total_json_nodes"] == 262148
    assert budget["visits"] == 262148


@pytest.mark.parametrize(
    "allowance,visits,depth,reason",
    [(65, 65, 64, "visit_limit"), (66, 66, 65, "depth_limit"), (100000, 66, 65, "depth_limit")],
    ids=["no-lookahead-at-work-limit", "depth-at-exact-work-limit", "depth-before-work-limit"],
)
def test_diagnostic_census_depth_guard_leaves_unvisited_branch_unknown(
    tmp_path, allowance, visits, depth, reason
):
    deep = "private-deep-sentinel"
    for _ in range(65):
        deep = [deep]
    # Normal validation encounters the wide last child first; the fresh pass starts at root.
    header = {"private-deep": deep, "private-wide": [0] * 262145}
    source, budget, json_bytes = diagnostic_source_for(tmp_path, header, allowance)
    census = source["asar_diagnostic_census"]
    assert census == {
        "visit_budget": min(allowance, json_bytes),
        "visits": visits,
        "stop_reason": reason,
        "complete": False,
        "total_json_nodes": None,
        "max_depth_seen": depth,
    }
    assert budget["visits"] == visits
    assert source["asar_header"] == {"status": "unresolved", "reason": "node_limit"}
    assert source["asar_validation"]["max_depth_seen"] == 1
    assert source["asar_validation"]["census_complete"] is False
    assert "private" not in json.dumps(census)


@pytest.mark.parametrize(
    "state",
    [
        "missing",
        "empty",
        "javascript",
        "valid",
        "framing",
        "utf8",
        "json",
        "duplicate",
        "depth",
        "schema",
    ],
)
def test_diagnostic_census_is_null_without_original_node_limit_refusal(tmp_path, state):
    bundle, resources = resources_for(tmp_path)
    if state == "missing":
        resources.rmdir()
    else:
        archive = canonical_asar({"files": {}})
        if state == "empty":
            archive = b""
        elif state == "javascript":
            archive = b"// no plugin literals"
        elif state == "framing":
            archive = b"\0\0\0\0" + archive[4:]
        elif state == "utf8":
            archive = canonical_asar(None, json_bytes=b"\xff")
        elif state == "json":
            archive = canonical_asar(None, json_bytes=b"{")
        elif state == "duplicate":
            archive = canonical_asar(None, json_bytes=b'{"files":{},"files":{}}')
        elif state == "depth":
            header = 0
            for _ in range(66):
                header = [header]
            archive = canonical_asar(header)
        elif state == "schema":
            archive = canonical_asar({"private-key": "private-value"})
        (resources / ("public.js" if state == "javascript" else "app.asar")).write_bytes(archive)
    report = bundled_plugin_lifecycle(bundle)
    assert all(source["asar_diagnostic_census"] is None for source in report["sources"])
    assert report["asar_diagnostic_census_budget"] == {"visit_limit": 8388608, "visits": 0}


def test_diagnostic_census_global_eight_mib_visit_budget_is_shared_across_real_archives(tmp_path):
    bundle, resources = resources_for(tmp_path)
    wide = canonical_asar({"files": {}, "unvalidated": [0] * 3000000})
    for index in range(3):
        (resources / f"{index}.asar").write_bytes(wide)
    (resources / "3.asar").write_bytes(canonical_asar({"files": {}, "unvalidated": [0] * 262145}))
    del wide
    report = bundled_plugin_lifecycle(bundle)
    assert report["asar_diagnostic_census_budget"] == {"visit_limit": 8388608, "visits": 8388608}
    first, second, partial, exhausted = [
        source["asar_diagnostic_census"] for source in report["sources"]
    ]
    assert first["visits"] == second["visits"] == 3000003
    assert first["total_json_nodes"] == second["total_json_nodes"] == 3000003
    assert first["complete"] is second["complete"] is True
    assert first["max_depth_seen"] == second["max_depth_seen"] == 2
    assert partial == {
        "visit_budget": 2388602,
        "visits": 2388602,
        "stop_reason": "visit_limit",
        "complete": False,
        "total_json_nodes": None,
        "max_depth_seen": 2,
    }
    assert exhausted == {
        "visit_budget": 0,
        "visits": 0,
        "stop_reason": "visit_limit",
        "complete": False,
        "total_json_nodes": None,
        "max_depth_seen": None,
    }
    for source in report["sources"]:
        assert source["asar_header"] == {"status": "unresolved", "reason": "node_limit"}
        assert source["asar_validation"]["census_complete"] is False
        assert source["asar_validation"]["entries_seen"] is None
        assert source["loader_capture"]["candidate_count"] is None
        assert source["loader_observations"] == []
    assert report["loader_capture"]["candidate_count"] is None
    assert report["status"] == "unresolved"


def test_diagnostic_census_reuses_existing_read_and_mapping_without_private_projection(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    path = resources / "app.asar"
    path.write_bytes(canonical_asar({"private-key": ["private-sentinel"] * 262145}))
    original_open = Path.open
    original_map = codex_handoff.mmap.mmap
    opens, mappings = [], []

    def observe_open(target, *args, **kwargs):
        opens.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mappings.append(args[1])
        return original_map(*args, **kwargs)

    # Observe OS resource creation while the real reader and numeric census run unchanged.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        report = bundled_plugin_lifecycle(bundle)
    assert opens == [path]
    assert mappings == [path.stat().st_size]
    [source] = report["sources"]
    assert source["asar_diagnostic_census"]["total_json_nodes"] == 262147
    assert source["asar_header"]["reason"] == "node_limit"
    assert "private" not in json.dumps(report)


def loader_archive_inputs_with_json_nodes(node_count):
    body = public_loader_body()
    header = {
        "files": {
            "public.js": {
                "offset": "0",
                "size": len(body),
                "integrity": {
                    "algorithm": "SHA256",
                    "hash": "",
                    "blockSize": 1,
                    "blocks": [""] * (node_count - 10),
                },
            }
        }
    }
    return header, body


@pytest.mark.parametrize("node_count", [178845, 179958], ids=["measured-windows", "measured-macos"])
def test_measured_json_value_counts_reach_normal_validation_in_real_canonical_archives(
    tmp_path, node_count
):
    bundle, resources = resources_for(tmp_path)
    header, body = loader_archive_inputs_with_json_nodes(node_count)
    (resources / "app.asar").write_bytes(canonical_asar(header, body))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["asar_header"]["json_nodes"] == node_count
    assert source["asar_validation"]["stage"] == "complete"
    assert source["asar_validation"]["json_nodes_seen"] == node_count
    assert source["asar_validation"]["census_complete"] is True
    assert source["asar_validation"]["entries_seen"] == 2
    assert source["asar_diagnostic_census"] is None
    assert report["asar_diagnostic_census_budget"]["visits"] == 0
    assert len(source["loader_observations"]) == 1
    assert source["loader_capture"]["mapping_resolved"] is False
    assert report["status"] == "unresolved"


@pytest.mark.parametrize(
    "node_count,accepted",
    [(262143, True), (262144, True), (262145, False)],
    ids=["below-node-frontier-cap", "at-node-frontier-cap", "over-node-frontier-cap"],
)
def test_normal_json_value_frontier_policy_boundary_remains_finite(tmp_path, node_count, accepted):
    bundle, resources = resources_for(tmp_path)
    header, body = loader_archive_inputs_with_json_nodes(node_count)
    (resources / "app.asar").write_bytes(canonical_asar(header, body))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    if accepted:
        assert source["asar_header"]["status"] == "validated"
        assert source["asar_header"]["json_nodes"] == node_count
        assert source["asar_validation"]["json_nodes_seen"] == node_count
        assert source["asar_validation"]["json_frontier_lower_bound"] == node_count
        assert source["asar_validation"]["census_complete"] is True
        assert source["asar_diagnostic_census"] is None
        assert report["asar_diagnostic_census_budget"]["visits"] == 0
        assert len(source["loader_observations"]) == 1
    else:
        assert source["asar_header"] == {"status": "unresolved", "reason": "node_limit"}
        assert source["asar_validation"]["census_complete"] is False
        assert source["asar_validation"]["entries_seen"] is None
        assert source["asar_validation"]["json_frontier_lower_bound"] > 262144
        assert source["asar_diagnostic_census"]["complete"] is True
        assert source["asar_diagnostic_census"]["total_json_nodes"] == node_count
        assert source["asar_diagnostic_census"]["visits"] == node_count
        assert report["asar_diagnostic_census_budget"]["visits"] == node_count
        assert source["loader_capture"]["candidate_count"] is None
        assert source["loader_observations"] == []
    assert report["status"] == "unresolved"


@pytest.mark.parametrize(
    "case,reason,check",
    [
        ("root", "header_schema", "root_fields"),
        ("entry", "entry_schema", "file_fields"),
        ("path", "entry_path", "member_path"),
        ("offset", "entry_offset", "offset_spelling"),
        ("range", "entry_range", "file_range"),
        ("overlap", "entry_overlap", "overlap"),
    ],
)
def test_newly_admitted_json_still_requires_all_remaining_index_guards(
    tmp_path, case, reason, check
):
    bundle, resources = resources_for(tmp_path)
    header, body = loader_archive_inputs_with_json_nodes(179958)
    entry = header["files"]["public.js"]
    if case == "root":
        header["private-extra-field"] = "private-value"
    elif case == "entry":
        entry["private-extra-field"] = "private-value"
    elif case == "path":
        header["files"]["../private-name.js"] = header["files"].pop("public.js")
    elif case == "offset":
        entry["offset"] = "1e0"
    elif case == "range":
        entry["size"] = len(body) + 1
    else:
        header["files"]["private-second.js"] = {"offset": "0", "size": 1}
    (resources / "app.asar").write_bytes(canonical_asar(header, body))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_header"] == {"status": "unresolved", "reason": reason}
    assert source["asar_validation"]["census_complete"] is True
    assert source["asar_validation"]["schema_check"] == check
    assert 179958 <= source["asar_validation"]["json_nodes_seen"] < 262144
    assert source["asar_diagnostic_census"] is None
    assert report["asar_diagnostic_census_budget"]["visits"] == 0
    assert source["loader_capture"]["candidate_count"] is None
    assert source["loader_capture"]["scan_performed"] is False
    assert source["loader_observations"] == []
    assert "private" not in json.dumps(report)


def packed_range_archive(ranges):
    header = {
        "files": {
            f"private-{index}.bin": {"offset": str(start), "size": end - start}
            for index, (start, end) in enumerate(ranges)
        }
    }
    payload = b"x" * max((end for _start, end in ranges), default=0)
    archive = canonical_asar(header, payload)
    return archive, len(archive) - len(payload)


@pytest.mark.parametrize(
    "ranges,previous,current,relation",
    [
        ([(4, 12), (4, 12)], (4, 12), (4, 12), "same_range"),
        ([(5, 9), (2, 12)], (2, 12), (5, 9), "current_contained"),
        ([(5, 12), (2, 12)], (2, 12), (5, 12), "current_contained"),
        ([(3, 12), (3, 7)], (3, 7), (3, 12), "previous_contained"),
        ([(5, 12), (2, 8)], (2, 8), (5, 12), "crossing_overlap"),
        ([(0, 8), (4, 4), (5, 10)], (0, 8), (5, 10), "crossing_overlap"),
    ],
    ids=[
        "same-range",
        "nested",
        "nested-shared-end",
        "same-start-growing",
        "crossing",
        "empty-between",
    ],
)
def test_overlap_refusal_records_only_numeric_first_pair_with_sorted_relation(
    tmp_path, ranges, previous, current, relation
):
    bundle, resources = resources_for(tmp_path)
    archive, body_start = packed_range_archive(ranges)
    (resources / "app.asar").write_bytes(archive)
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    if relation == "same_range":
        assert source["asar_header"]["status"] == "validated"
        assert source["asar_header"]["excluded_non_js"] == len(ranges)
        assert source["asar_validation"]["stage"] == "complete"
        assert source["asar_validation"]["census_complete"] is True
        assert source["asar_validation"]["entries_seen"] == len(ranges) + 1
        assert source["asar_overlap_diagnostic"] is None
        assert source["loader_capture"]["candidate_count"] is None
        assert source["loader_capture"]["scan_performed"] is False
        assert source["loader_observations"] == []
        assert "private" not in json.dumps(report)
        return
    assert source["asar_header"] == {"status": "unresolved", "reason": "entry_overlap"}
    assert source["asar_validation"]["stage"] == "ranges"
    assert source["asar_validation"]["schema_check"] == "overlap"
    assert source["asar_validation"]["census_complete"] is True
    assert source["asar_validation"]["entries_seen"] == len(ranges) + 1
    assert source["asar_diagnostic_census"] is None
    assert source["loader_capture"]["candidate_count"] is None
    assert source["loader_capture"]["scan_performed"] is False
    assert source["loader_observations"] == []
    diagnostic = source["asar_overlap_diagnostic"]
    assert diagnostic == {
        "previous_start": body_start + previous[0],
        "previous_end": body_start + previous[1],
        "current_start": body_start + current[0],
        "current_end": body_start + current[1],
        "relation": relation,
    }
    assert all(type(diagnostic[key]) is int for key in diagnostic if key != "relation")
    assert body_start <= diagnostic["previous_start"] < diagnostic["previous_end"] <= len(archive)
    assert body_start <= diagnostic["current_start"] < diagnostic["current_end"] <= len(archive)
    assert "private" not in json.dumps(report)


@pytest.mark.parametrize(
    "ranges",
    [
        [],
        [(0, 4), (4, 8)],
        [(0, 8), (3, 3), (8, 12)],
        [(0, 0), (0, 4), (4, 4), (4, 8)],
    ],
    ids=["empty-index", "touching", "empty-inside", "empty-at-boundaries"],
)
def test_empty_and_touching_packed_ranges_stay_accepted_without_overlap_diagnostic(
    tmp_path, ranges
):
    bundle, resources = resources_for(tmp_path)
    archive, _body_start = packed_range_archive(ranges)
    (resources / "app.asar").write_bytes(archive)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["asar_validation"]["stage"] == "complete"
    assert source["asar_overlap_diagnostic"] is None


def test_overlap_observation_stops_at_first_original_sorted_refusal(tmp_path):
    bundle, resources = resources_for(tmp_path)
    archive, body_start = packed_range_archive([(20, 26), (23, 29), (5, 9), (2, 6)])
    (resources / "app.asar").write_bytes(archive)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"] == {"status": "unresolved", "reason": "entry_overlap"}
    assert source["asar_validation"]["entries_seen"] == 5
    assert source["asar_overlap_diagnostic"] == {
        "previous_start": body_start + 2,
        "previous_end": body_start + 6,
        "current_start": body_start + 5,
        "current_end": body_start + 9,
        "relation": "crossing_overlap",
    }
    assert source["loader_capture"]["scan_performed"] is False
    assert source["loader_capture"]["candidate_count"] is None
    assert source["loader_observations"] == []


@pytest.mark.parametrize(
    "state,reason",
    [
        ("missing-file", "not_scanned"),
        ("empty-asar", "not_scanned"),
        ("standalone-js", None),
        ("framing", "unsupported_framing"),
        ("utf8", "header_json"),
        ("json", "header_json"),
        ("schema", "header_schema"),
        ("offset", "entry_offset"),
        ("range", "entry_range"),
        ("depth", "depth_limit"),
        ("nodes", "node_limit"),
        ("byte-budget", "not_scanned"),
    ],
)
def test_overlap_diagnostic_is_null_before_range_pass_or_without_archive(tmp_path, state, reason):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    _bundle, resources = resources_for(tmp_path)
    path = resources / ("public.js" if state == "standalone-js" else "app.asar")
    archive = canonical_asar({"files": {}})
    if state == "empty-asar":
        archive = b""
    elif state == "standalone-js":
        archive = b"// public source without plugin literals"
    elif state == "framing":
        archive = b"\0\0\0\0" + archive[4:]
    elif state == "utf8":
        archive = canonical_asar(None, json_bytes=b"\xff")
    elif state == "json":
        archive = canonical_asar(None, json_bytes=b"{")
    elif state == "schema":
        archive = canonical_asar({"private-key": "private-value"})
    elif state == "offset":
        archive = canonical_asar({"files": {"private.bin": {"offset": "01", "size": 1}}}, b"x")
    elif state == "range":
        archive = canonical_asar({"files": {"private.bin": {"offset": "0", "size": 2}}}, b"x")
    elif state == "depth":
        header = 0
        for _ in range(66):
            header = [header]
        archive = canonical_asar(header)
    elif state == "nodes":
        archive = canonical_asar({"files": {}, "private-key": [0] * 262145})
    if state != "missing-file":
        path.write_bytes(archive)
    source = _plugin_source_references(
        resources, path, 0 if state == "byte-budget" else len(archive)
    )
    assert source["asar_overlap_diagnostic"] is None
    assert source["asar_header"].get("reason") == reason
    assert "private" not in json.dumps(source)


def test_overlap_diagnostic_reuses_single_existing_file_open_and_mapping(tmp_path, monkeypatch):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    archive, body_start = packed_range_archive([(0, 5), (3, 8)])
    path = resources / "app.asar"
    path.write_bytes(archive)
    original_open = Path.open
    original_map = codex_handoff.mmap.mmap
    opened, mapped = [], []

    def observe_open(target, *args, **kwargs):
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    # Observe OS resource creation; the real reader and refusal remain the subject.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert opened == [path]
    assert mapped == [len(archive)]
    assert source["asar_header"] == {"status": "unresolved", "reason": "entry_overlap"}
    assert source["asar_overlap_diagnostic"]["previous_start"] == body_start
    assert source["asar_overlap_diagnostic"]["relation"] == "crossing_overlap"


def canonical_loader_archive_with_aliases(names):
    body = public_loader_body()
    return canonical_asar(
        {"files": {name: {"offset": "0", "size": len(body)} for name in names}}, body
    )


@pytest.mark.parametrize("aliases", [2, 3], ids=["two-aliases", "three-aliases"])
def test_supported_exact_js_aliases_validate_but_stop_loader_before_matching(tmp_path, aliases):
    bundle, resources = resources_for(tmp_path)
    names = [f"public-{index}.js" for index in range(aliases)]
    (resources / "app.asar").write_bytes(canonical_loader_archive_with_aliases(names))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["asar_header"]["packed_js_entries"] == aliases
    assert source["asar_validation"]["entries_seen"] == aliases + 1
    assert source["asar_validation"]["stage"] == "complete"
    assert source["asar_overlap_diagnostic"] is None
    assert source["loader_capture"]["reason"] == "ambiguous_entry_range"
    assert source["loader_capture"]["status"] == "unresolved"
    assert source["loader_capture"]["scan_performed"] is False
    assert source["loader_capture"]["candidate_count"] is None
    assert source["loader_capture"]["captured_count"] == 0
    assert source["loader_capture"]["coverage_complete"] is False
    assert source["loader_capture"]["duplicate_candidates"] is False
    assert source["loader_observations"] == []
    assert source["literal_counts"] == {"plugin/install": 6, "plugin/installed": 8}
    assert len(source["references"]) == 14
    assert len(source["module_observations"]) == 1
    assert report["loader_capture"]["reason"] == "not_scanned"
    assert report["loader_capture"]["candidate_count"] is None
    assert report["loader_capture"]["scan_performed"] is False
    assert report["status"] == "unresolved"


def test_js_non_js_shared_range_keeps_only_existing_js_eligibility(tmp_path):
    bundle, resources = resources_for(tmp_path)
    (resources / "app.asar").write_bytes(
        canonical_loader_archive_with_aliases(["only.js", "same.txt"])
    )
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["asar_header"]["packed_js_entries"] == 1
    assert source["asar_header"]["excluded_non_js"] == 1
    assert source["asar_overlap_diagnostic"] is None
    assert source["loader_capture"]["scan_performed"] is True
    assert source["loader_capture"]["candidate_count"] == 1
    assert source["loader_capture"]["captured_count"] == 1
    assert source["loader_observations"][0]["entry"]["relative_path"] == "only.js"
    assert source["loader_capture"]["mapping_resolved"] is False


def test_js_aliases_without_complete_prior_context_do_not_block_unique_eligible_range(tmp_path):
    bundle, resources = resources_for(tmp_path)
    main = public_loader_body() + b" " * 40000
    unrelated = b"// no RPC or module references"
    header = {
        "files": {
            "main.js": {"offset": "0", "size": len(main)},
            "a.js": {"offset": str(len(main)), "size": len(unrelated)},
            "b.js": {"offset": str(len(main)), "size": len(unrelated)},
        }
    }
    (resources / "app.asar").write_bytes(canonical_asar(header, main + unrelated))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["packed_js_entries"] == 3
    assert source["asar_header"]["status"] == "validated"
    assert source["loader_capture"]["scan_performed"] is True
    assert source["loader_capture"]["candidate_count"] == 1
    assert source["loader_capture"]["captured_count"] == 1
    assert source["loader_observations"][0]["entry"]["relative_path"] == "main.js"
    assert source["loader_capture"]["coverage_complete"] is False


def test_unique_eligible_js_ranges_keep_existing_duplicate_candidate_matching(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = public_loader_body() + b" " * 40000
    header = {
        "files": {
            "one.js": {"offset": "0", "size": len(body)},
            "two.js": {"offset": str(len(body)), "size": len(body)},
        }
    }
    (resources / "app.asar").write_bytes(canonical_asar(header, body + body))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["loader_capture"]["scan_performed"] is True
    assert source["loader_capture"]["candidate_count"] == 2
    assert source["loader_capture"]["reason"] == "duplicate_candidates"
    assert source["loader_capture"]["duplicate_candidates"] is True
    assert source["loader_capture"]["captured_count"] == 0
    assert source["loader_observations"] == []


@pytest.mark.parametrize(
    "relation", ["current_contained", "previous_contained", "crossing_overlap"]
)
def test_js_alias_groups_still_refuse_later_genuine_overlap_before_loader_guard(tmp_path, relation):
    bundle, resources = resources_for(tmp_path)
    body = public_loader_body()
    length = len(body)
    start, end = (
        (1, length - 1)
        if relation == "current_contained"
        else (0, length + 1)
        if relation == "previous_contained"
        else (length - 1, length + 1)
    )
    files = {f"alias-{index}.js": {"offset": "0", "size": length} for index in range(3)}
    files["partial.js"] = {"offset": str(start), "size": end - start}
    payload = body + b"x"
    archive = canonical_asar({"files": files}, payload)
    body_start = len(archive) - len(payload)
    (resources / "app.asar").write_bytes(archive)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"] == {"status": "unresolved", "reason": "entry_overlap"}
    assert source["asar_validation"]["entries_seen"] == 5
    assert source["asar_overlap_diagnostic"] == {
        "previous_start": body_start,
        "previous_end": body_start + length,
        "current_start": body_start + start,
        "current_end": body_start + end,
        "relation": relation,
    }
    assert source["loader_capture"]["reason"] == "asar_header_unresolved"
    assert source["loader_capture"]["scan_performed"] is False
    assert source["loader_capture"]["candidate_count"] is None
    assert source["loader_observations"] == []


def test_exact_alias_groups_preserve_empty_and_touching_range_acceptance(tmp_path):
    bundle, resources = resources_for(tmp_path)
    archive, _body_start = packed_range_archive([(0, 8), (0, 8), (4, 4), (8, 12), (8, 12)])
    (resources / "app.asar").write_bytes(archive)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["asar_header"]["excluded_non_js"] == 5
    assert source["asar_validation"]["entries_seen"] == 6
    assert source["asar_overlap_diagnostic"] is None


@pytest.mark.parametrize(
    "case,reason",
    [
        ("type", "entry_schema"),
        ("offset", "entry_offset"),
        ("path", "entry_path"),
        ("range", "entry_range"),
    ],
)
def test_exact_alias_shape_never_bypasses_earlier_entry_guards(tmp_path, case, reason):
    bundle, resources = resources_for(tmp_path)
    body = public_loader_body()
    second = {"offset": "0", "size": len(body)}
    name = "other.js"
    if case == "type":
        second["size"] = True
    elif case == "offset":
        second["offset"] = 0
    elif case == "path":
        name = "../other.js"
    else:
        second["size"] = len(body) + 1
    header = {"files": {"one.js": {"offset": "0", "size": len(body)}, name: second}}
    (resources / "app.asar").write_bytes(canonical_asar(header, body))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"] == {"status": "unresolved", "reason": reason}
    assert source["asar_overlap_diagnostic"] is None
    assert source["loader_capture"]["scan_performed"] is False
    assert source["loader_capture"]["candidate_count"] is None
    assert source["loader_observations"] == []


def test_ambiguous_eligible_aliases_add_no_file_open_or_mapping(tmp_path, monkeypatch):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    path = resources / "app.asar"
    archive = canonical_loader_archive_with_aliases(["one.js", "two.js"])
    path.write_bytes(archive)
    original_open = Path.open
    original_map = codex_handoff.mmap.mmap
    opened, mapped = [], []

    def observe_open(target, *args, **kwargs):
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    # Count real OS resource creation; the parser and eligibility guard stay unchanged.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert opened == [path]
    assert mapped == [len(archive)]
    assert source["asar_header"]["status"] == "validated"
    assert source["loader_capture"]["reason"] == "ambiguous_entry_range"
    assert source["loader_capture"]["scan_performed"] is False


KNOWN_IMPORT = b'n.e(525659).then(n.bind(n,"P27Z"))'


def entry_prefix_body(selector=KNOWN_IMPORT, *, rpc_count=14, prefix=b"// public entry prefix\n"):
    return (
        prefix
        + b" " * 20000
        + b"'plugin/install';" * (6 if rpc_count == 14 else 8)
        + selector
        + b";'plugin/installed';" * 8
        + b"var modules={fGFs(e,t,n){}};"
    )


def write_prefix_archive(resources, body, *, name="app.asar", entry="public.js", aliases=1):
    files = {entry: {"offset": "0", "size": len(body)}}
    for index in range(1, aliases):
        files[f"alias-{index}.js"] = {"offset": "0", "size": len(body)}
    raw = canonical_asar({"files": files}, body)
    (resources / name).write_bytes(raw)
    return len(raw) - len(body)


def test_known_import_observes_only_unique_validated_entry_prefix_without_replacing_loader(
    tmp_path,
):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body()
    body_start = write_prefix_archive(resources, body)
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["loader_capture"]["candidate_count"] == 0
    assert source["loader_capture"]["reason"] == "absent_in_scanned_ranges"
    assert source["loader_observations"] == []
    [observation] = source["entry_prefix_observations"]
    assert observation["entry"] == {
        "status": "packed_js",
        "relative_path": "public.js",
        "offset": body_start,
        "size": len(body),
    }
    assert observation["selector_offset"] == body_start + body.index(KNOWN_IMPORT)
    assert observation["selector_bytes"] == 34
    assert observation["context_start"] == body_start
    assert observation["context_bytes"] == len(body)
    assert observation["context"].encode() == body
    assert observation["context_limit_bytes"] == 32768
    assert observation["status"] == "unresolved"
    assert observation["mapping_resolved"] is False
    assert observation["definitions_resolved"] is False
    assert observation["lexical_context_verified"] is False
    assert observation["loader_binding_established"] is False
    assert source["entry_prefix_capture"]["selector_count"] == 1
    assert source["entry_prefix_capture"]["containing_entry_count"] == 1
    assert source["entry_prefix_capture"]["captured_count"] == 1
    assert report["entry_prefix_capture"]["captured_count"] == 1
    assert report["entry_prefix_capture"]["prefix_bytes_read"] <= 32768
    assert (
        len(source["references"])
        + len(source["module_observations"])
        + len(source["entry_prefix_observations"])
        == 16
    )


@pytest.mark.parametrize(
    "selector,present",
    [
        (b"n.e(525659).then(n.bind(n,'P27Z'))", True),
        (b"n.e(5256590).then(n.bind(n,'P27Z'))", False),
        (b"n.e(525659).then(n.bind(n,'P27ZX'))", False),
        (b"n.e(525659).then(n.bind(n,'P27Z\"))", False),
        (b"x.e(525659).then(x.bind(x,'P27Z'))", False),
    ],
    ids=["single-quote", "near-chunk", "near-module", "mismatched-quotes", "other-literal"],
)
def test_entry_prefix_selector_uses_only_grounded_exact_quoted_literal(tmp_path, selector, present):
    bundle, resources = resources_for(tmp_path)
    write_prefix_archive(resources, entry_prefix_body(selector))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["entry_prefix_capture"]["selector_count"] == int(present)
    assert len(source["entry_prefix_observations"]) == int(present)
    assert source["loader_capture"]["candidate_count"] == 0


def test_entry_prefix_deduplicates_overlapping_rpc_windows_with_original_utf8_byte_offsets(
    tmp_path,
):
    bundle, resources = resources_for(tmp_path)
    body = bytearray(entry_prefix_body())
    context_start = body.index(b"'plugin/install'") - 16384
    body[context_start - 1 : context_start + 3] = "😀".encode()
    body = bytes(body)
    body_start = write_prefix_archive(resources, body)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert "\ufffd" in source["references"][0]["context"]
    assert sum(KNOWN_IMPORT.decode() in ref["context"] for ref in source["references"]) == 14
    assert source["entry_prefix_capture"]["selector_count"] == 1
    [observation] = source["entry_prefix_observations"]
    assert observation["selector_offset"] == body_start + body.index(KNOWN_IMPORT)
    assert observation["supporting_reference_indices"] == list(range(14))
    assert observation["context"].encode() == body


def test_entry_prefix_never_searches_module_context_or_other_source_regions(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = (
        b" " * 20000
        + b"'plugin/install';" * 6
        + b"'plugin/installed';" * 8
        + b" " * 40000
        + b"var modules={fGFs(e,t,n){"
        + KNOWN_IMPORT
        + b"}};"
    )
    write_prefix_archive(resources, body)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert all(KNOWN_IMPORT.decode() not in ref["context"] for ref in source["references"])
    assert KNOWN_IMPORT.decode() in source["module_observations"][0]["context"]
    assert source["entry_prefix_capture"]["selector_count"] == 0
    assert source["entry_prefix_observations"] == []


def test_entry_prefix_refuses_multiple_observed_selector_positions(tmp_path):
    bundle, resources = resources_for(tmp_path)
    write_prefix_archive(resources, entry_prefix_body(KNOWN_IMPORT + b";" + KNOWN_IMPORT))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["entry_prefix_capture"]["selector_count"] == 2
    assert source["entry_prefix_capture"]["ambiguous"] is True
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0
    assert source["entry_prefix_observations"] == []


def test_entry_prefix_counts_logical_aliases_without_choosing_a_path(tmp_path):
    bundle, resources = resources_for(tmp_path)
    write_prefix_archive(resources, entry_prefix_body(), aliases=2)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["loader_capture"]["reason"] == "ambiguous_entry_range"
    assert source["entry_prefix_capture"]["selector_count"] == 1
    assert source["entry_prefix_capture"]["containing_entry_count"] == 2
    assert source["entry_prefix_capture"]["reason"] == "ambiguous_containing_entries"
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0
    assert source["entry_prefix_observations"] == []


def test_entry_prefix_requires_entire_support_context_not_just_contained_selector(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body()
    split = body.index(KNOWN_IMPORT) + len(KNOWN_IMPORT) + 2
    header = {
        "files": {
            "first.js": {"offset": "0", "size": split},
            "second.js": {"offset": str(split), "size": len(body) - split},
        }
    }
    (resources / "app.asar").write_bytes(canonical_asar(header, body))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["entry_prefix_capture"]["selector_count"] == 1
    assert source["entry_prefix_capture"]["containing_entry_count"] == 0
    assert source["entry_prefix_capture"]["reason"] == "no_containing_validated_js_entry"
    assert source["entry_prefix_observations"] == []


@pytest.mark.parametrize("priority", ["full-rpc", "loader-excerpt"])
def test_entry_prefix_keeps_original_sixteen_slot_observation_priority(tmp_path, priority):
    bundle, resources = resources_for(tmp_path)
    body = (
        entry_prefix_body(rpc_count=16)
        if priority == "full-rpc"
        else entry_prefix_body() + b";var hashes={525659:'known'};"
    )
    write_prefix_archive(resources, body)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert (
        len(source["references"])
        + len(source["module_observations"])
        + len(source["loader_observations"])
        == 16
    )
    assert source["entry_prefix_capture"]["selector_count"] == 1
    assert source["entry_prefix_capture"]["containing_entry_count"] == 1
    assert source["entry_prefix_capture"]["budget_omitted"] is True
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0
    assert source["entry_prefix_observations"] == []
    if priority == "loader-excerpt":
        assert source["loader_capture"]["candidate_count"] == 1
        assert len(source["loader_observations"]) == 1


@pytest.mark.parametrize(
    "length", [32767, 32768, 50000], ids=["entry-end", "prefix-cap", "over-prefix-cap"]
)
def test_entry_prefix_is_clipped_to_member_and_thirty_two_kib(tmp_path, length):
    bundle, resources = resources_for(tmp_path)
    base = entry_prefix_body()
    body = base + b" " * (length - len(base))
    start = write_prefix_archive(resources, body)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    [observation] = source["entry_prefix_observations"]
    assert observation["context_start"] == start
    assert observation["context_bytes"] == min(length, 32768)
    assert observation["context"].encode() == body[:32768]
    assert observation["context_truncated"] is (length > 32768)
    assert observation["entry"]["size"] == length


def test_entry_prefix_uses_existing_short_mapped_prefix_without_extending_it(tmp_path):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    _bundle, resources = resources_for(tmp_path)
    base = entry_prefix_body()
    body = base + b" " * (60000 - len(base))
    start = write_prefix_archive(resources, body)
    source = _plugin_source_references(resources, resources / "app.asar", start + 25000)
    [observation] = source["entry_prefix_observations"]
    assert source["bytes_scanned"] == start + 25000
    assert source["byte_limit_reached"] is True
    assert source["loader_capture"]["coverage_complete"] is False
    assert observation["context_bytes"] == 25000
    assert observation["context"].encode() == body[:25000]
    assert observation["entry"]["size"] == 60000
    assert observation["context_truncated"] is True


@pytest.mark.parametrize("sources", [2, 3], ids=["two-sources", "three-sources"])
def test_later_global_selector_ambiguity_discards_only_provisional_prefix_without_rereading(
    tmp_path, sources
):
    bundle, resources = resources_for(tmp_path)
    bodies = []
    absolute_offsets = []
    for index in range(sources):
        base = entry_prefix_body(prefix=f"// PREFIX_{index}_EXCLUDED\n".encode())
        body = base + b" " * (50000 - len(base))
        bodies.append(body)
        start = write_prefix_archive(resources, body, name=f"{index}.asar")
        absolute_offsets.append(start + body.index(KNOWN_IMPORT))
    assert len(set(absolute_offsets)) == 1
    report = bundled_plugin_lifecycle(bundle)
    assert report["entry_prefix_capture"]["selector_count"] == sources
    assert report["entry_prefix_capture"]["captured_count"] == 0
    assert report["entry_prefix_capture"]["reason"] == "global_ambiguity"
    assert report["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    offsets = [source["entry_prefix_capture"]["selector_offset"] for source in report["sources"]]
    assert offsets[0] is not None
    for index, source in enumerate(report["sources"]):
        assert source["entry_prefix_capture"]["selector_count"] == 1
        assert source["entry_prefix_capture"]["prefix_bytes_read"] == (32768 if index == 0 else 0)
        assert source["entry_prefix_observations"] == []
        assert f"PREFIX_{index}_EXCLUDED" not in json.dumps(report)
    assert all(source["loader_capture"]["candidate_count"] == 0 for source in report["sources"])


@pytest.mark.parametrize(
    "state", ["unvalidated", "non-js", "unpacked", "standalone", "empty", "byte-budget"]
)
def test_entry_prefix_has_no_excerpt_without_validated_containing_packed_js(tmp_path, state):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body()
    if state == "standalone":
        path = resources / "public.js"
        path.write_bytes(body)
    elif state == "empty":
        path = resources / "app.asar"
        path.touch()
    else:
        entry = {"offset": "0", "size": len(body)}
        header = {"files": {"public.bin" if state == "non-js" else "public.js": entry}}
        if state == "unvalidated":
            header["unsupported"] = 0
        if state == "unpacked":
            entry.pop("offset")
            entry["unpacked"] = True
        path = resources / "app.asar"
        path.write_bytes(canonical_asar(header, body))
    source = (
        _plugin_source_references(resources, path, 0)
        if state == "byte-budget"
        else bundled_plugin_lifecycle(bundle)["sources"][0]
    )
    assert source["entry_prefix_observations"] == []
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0
    if state not in {"empty", "byte-budget"}:
        assert source["entry_prefix_capture"]["selector_count"] == 1


@pytest.mark.parametrize("invalid_at_cap", [False, True], ids=["invalid-prefix", "split-utf8-cap"])
def test_entry_prefix_invalid_or_incomplete_utf8_fails_honestly_without_excerpt(
    tmp_path, invalid_at_cap
):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body()
    if invalid_at_cap:
        body += b" " * (32767 - len(body)) + "€".encode()
    else:
        body = b"\xff" + body
    write_prefix_archive(resources, body)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["loader_capture"]["candidate_count"] == 0
    assert source["entry_prefix_capture"]["reason"] == "prefix_utf8_unavailable"
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == min(len(body), 32768)
    assert source["entry_prefix_observations"] == []


def test_entry_prefix_reuses_one_open_mapping_and_excludes_other_member_payloads(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    main = entry_prefix_body() + b" " * 40000
    excluded = b"PRIVATE_EXCLUDED_PAYLOAD"
    header = {
        "files": {
            "public.js": {"offset": "0", "size": len(main)},
            "excluded.bin": {"offset": str(len(main)), "size": len(excluded)},
            "unpacked.js": {"size": 1, "unpacked": True},
            "linked.js": {"link": "unpacked.js"},
        }
    }
    path = resources / "app.asar"
    raw = canonical_asar(header, main + excluded)
    path.write_bytes(raw)
    unpacked = resources / "app.asar.unpacked"
    unpacked.mkdir()
    (unpacked / "unpacked.js").write_bytes(b"PRIVATE_UNPACKED_FILE")
    original_open = Path.open
    original_map = codex_handoff.mmap.mmap
    opened, mapped = [], []

    def observe_open(target, *args, **kwargs):
        assert target == path
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    # Real file/mapping boundaries reject attempts to open excluded member files.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        report = bundled_plugin_lifecycle(bundle)
    assert opened == [path]
    assert mapped == [len(raw)]
    [source] = report["sources"]
    assert source["entry_prefix_observations"][0]["entry"]["relative_path"] == "public.js"
    assert source["entry_prefix_observations"][0]["context_bytes"] == 32768
    assert "PRIVATE_EXCLUDED_PAYLOAD" not in json.dumps(report)
    assert "PRIVATE_UNPACKED_FILE" not in json.dumps(report)


def write_anchor_relation_archive(
    resources, boundary="both", *, aliases=1, empty_inside=False, non_js=False, rpc_count=14
):
    body = entry_prefix_body(rpc_count=rpc_count)
    anchor = body.index(KNOWN_IMPORT)
    start = 0 if boundary == "after" else anchor - 5
    end = len(body) if boundary == "before" else anchor + len(KNOWN_IMPORT) + 5
    name = "private-target.bin" if non_js else "private-target.js"
    files = {name: {"offset": str(start), "size": end - start}}
    for index in range(1, aliases):
        files[f"private-alias-{index}.js"] = {"offset": str(start), "size": end - start}
    if start:
        files["before.bin"] = {"offset": "0", "size": start}
    if end < len(body):
        files["after.bin"] = {"offset": str(end), "size": len(body) - end}
    if empty_inside:
        files["empty.js"] = {"offset": str(anchor + 10), "size": 0}
    raw = canonical_asar({"files": files}, body)
    (resources / "app.asar").write_bytes(raw)
    origin = len(raw) - len(body)
    return origin, body, origin + start, origin + end


def test_failed_full_context_association_adds_only_numeric_anchor_relation(tmp_path):
    bundle, resources = resources_for(tmp_path)
    origin, body, start, end = write_anchor_relation_archive(resources)
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["entry_prefix_capture"]["containing_entry_count"] == 0
    assert source["entry_prefix_capture"]["reason"] == "no_containing_validated_js_entry"
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0
    assert source["entry_prefix_observations"] == []
    relation = source["entry_prefix_anchor_relation"]
    assert relation["status"] == "unresolved"
    assert relation["coordinate_system"] == "archive_bytes_half_open"
    assert relation["anchor_start"] == origin + body.index(KNOWN_IMPORT)
    assert relation["anchor_end"] == relation["anchor_start"] + 34
    assert relation["anchor_containing_js_entries"] == 1
    assert relation["anchor_intersecting_js_entries"] == 1
    assert relation["unique_entry_start"] == start
    assert relation["unique_entry_end"] == end
    rows = relation["support_relations"]
    assert len(rows) == 14
    assert [row["reference_index"] for row in rows] == list(range(14))
    for row in rows:
        ref = source["references"][row["reference_index"]]
        assert row["context_start"] == ref["context_start"]
        assert row["context_end"] == ref["context_start"] + ref["context_bytes"]
        assert row["before_bytes"] == start - row["context_start"] > 0
        assert row["after_bytes"] == row["context_end"] - end > 0
    assert "private" not in json.dumps(relation)
    assert KNOWN_IMPORT.decode() not in json.dumps(relation)


@pytest.mark.parametrize("boundary", ["before", "after"])
def test_anchor_relation_distinguishes_support_before_or_after_unique_js_member(tmp_path, boundary):
    bundle, resources = resources_for(tmp_path)
    _origin, _body, start, end = write_anchor_relation_archive(resources, boundary)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    relation = source["entry_prefix_anchor_relation"]
    assert relation["anchor_containing_js_entries"] == 1
    assert relation["anchor_intersecting_js_entries"] == 1
    assert (relation["unique_entry_start"], relation["unique_entry_end"]) == (start, end)
    for row in relation["support_relations"]:
        assert row["before_bytes"] == (start - row["context_start"] if boundary == "before" else 0)
        assert row["after_bytes"] == (row["context_end"] - end if boundary == "after" else 0)
        assert (row["before_bytes"] > 0) is (boundary == "before")
        assert (row["after_bytes"] > 0) is (boundary == "after")
    assert source["entry_prefix_capture"]["containing_entry_count"] == 0
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0
    assert source["entry_prefix_observations"] == []


def test_anchor_relation_split_selector_counts_only_positive_js_intersections(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body()
    split = body.index(KNOWN_IMPORT) + 17
    header = {
        "files": {
            "before.js": {"offset": "0", "size": split},
            "after.js": {"offset": str(split), "size": len(body) - split},
        }
    }
    (resources / "app.asar").write_bytes(canonical_asar(header, body))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    relation = source["entry_prefix_anchor_relation"]
    assert relation["anchor_containing_js_entries"] == 0
    assert relation["anchor_intersecting_js_entries"] == 2
    assert relation["unique_entry_start"] is None
    assert relation["unique_entry_end"] is None
    assert relation["support_relations"] is None
    assert source["entry_prefix_capture"]["reason"] == "no_containing_validated_js_entry"
    assert source["entry_prefix_observations"] == []


def test_anchor_relation_zero_js_scope_does_not_infer_an_excluded_entry_kind(tmp_path):
    bundle, resources = resources_for(tmp_path)
    write_anchor_relation_archive(resources, non_js=True)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["packed_js_entries"] == 0
    relation = source["entry_prefix_anchor_relation"]
    assert relation["anchor_containing_js_entries"] == 0
    assert relation["anchor_intersecting_js_entries"] == 0
    assert relation["unique_entry_start"] is relation["unique_entry_end"] is None
    assert relation["support_relations"] is None
    assert set(relation) == {
        "status",
        "coordinate_system",
        "anchor_start",
        "anchor_end",
        "anchor_containing_js_entries",
        "anchor_intersecting_js_entries",
        "unique_entry_start",
        "unique_entry_end",
        "support_relations",
    }


def test_anchor_relation_counts_logical_aliases_and_keeps_bounds_and_rows_null(tmp_path):
    bundle, resources = resources_for(tmp_path)
    write_anchor_relation_archive(resources, aliases=2)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["status"] == "validated"
    relation = source["entry_prefix_anchor_relation"]
    assert relation["anchor_containing_js_entries"] == 2
    assert relation["anchor_intersecting_js_entries"] == 2
    assert relation["unique_entry_start"] is relation["unique_entry_end"] is None
    assert relation["support_relations"] is None
    assert source["entry_prefix_capture"]["containing_entry_count"] == 0
    assert source["entry_prefix_capture"]["ambiguous"] is False
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0


def test_empty_js_entry_strictly_inside_anchor_is_not_positive_intersection(tmp_path):
    bundle, resources = resources_for(tmp_path)
    write_anchor_relation_archive(resources, empty_inside=True)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["packed_js_entries"] == 2
    relation = source["entry_prefix_anchor_relation"]
    assert relation["anchor_containing_js_entries"] == 1
    assert relation["anchor_intersecting_js_entries"] == 1
    assert relation["support_relations"] is not None
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0


def test_unique_js_anchor_container_ignores_other_non_js_shared_range(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body()
    start = body.index(KNOWN_IMPORT) - 5
    end = start + 44
    header = {
        "files": {
            "target.js": {"offset": str(start), "size": end - start},
            "other.bin": {"offset": str(start), "size": end - start},
            "before.bin": {"offset": "0", "size": start},
            "after.bin": {"offset": str(end), "size": len(body) - end},
        }
    }
    (resources / "app.asar").write_bytes(canonical_asar(header, body))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"]["status"] == "validated"
    assert source["asar_header"]["packed_js_entries"] == 1
    relation = source["entry_prefix_anchor_relation"]
    assert relation["anchor_containing_js_entries"] == 1
    assert relation["anchor_intersecting_js_entries"] == 1
    assert relation["support_relations"] is not None
    assert source["entry_prefix_observations"] == []


def test_genuine_js_overlap_is_still_refused_before_numeric_relation(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body()
    anchor = body.index(KNOWN_IMPORT)
    header = {
        "files": {
            "one.js": {"offset": str(anchor - 5), "size": 44},
            "other.js": {"offset": str(anchor + 20), "size": 40},
        }
    }
    (resources / "app.asar").write_bytes(canonical_asar(header, body))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["asar_header"] == {"status": "unresolved", "reason": "entry_overlap"}
    assert source["entry_prefix_capture"]["reason"] == "unvalidated_index"
    assert source["entry_prefix_anchor_relation"] is None
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0


@pytest.mark.parametrize(
    "state",
    [
        "successful-prefix",
        "no-selector",
        "multiple-selectors",
        "full-context-aliases",
        "unvalidated",
        "empty",
        "byte-budget",
    ],
)
def test_anchor_relation_is_null_unless_original_full_context_match_count_is_zero(tmp_path, state):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body(
        b"not-the-selector"
        if state == "no-selector"
        else KNOWN_IMPORT + b";" + KNOWN_IMPORT
        if state == "multiple-selectors"
        else KNOWN_IMPORT
    )
    if state == "empty":
        (resources / "app.asar").touch()
    elif state == "unvalidated":
        (resources / "app.asar").write_bytes(canonical_asar({"files": {}, "unsupported": 0}, body))
    else:
        write_prefix_archive(resources, body, aliases=2 if state == "full-context-aliases" else 1)
    source = (
        _plugin_source_references(resources, resources / "app.asar", 0)
        if state == "byte-budget"
        else bundled_plugin_lifecycle(bundle)["sources"][0]
    )
    assert source["entry_prefix_anchor_relation"] is None
    if state == "successful-prefix":
        assert len(source["entry_prefix_observations"]) == 1
    else:
        assert source["entry_prefix_observations"] == []


def test_anchor_relation_uses_existing_mapped_support_bounds_without_reading_entry_tail(tmp_path):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    _bundle, resources = resources_for(tmp_path)
    base = entry_prefix_body()
    body = base + b" " * (60000 - len(base))
    start = body.index(KNOWN_IMPORT) - 5
    header = {
        "files": {
            "before.bin": {"offset": "0", "size": start},
            "target.js": {"offset": str(start), "size": len(body) - start},
        }
    }
    raw = canonical_asar(header, body)
    origin = len(raw) - len(body)
    path = resources / "app.asar"
    path.write_bytes(raw)
    mapped_end = origin + 25000
    source = _plugin_source_references(resources, path, mapped_end)
    relation = source["entry_prefix_anchor_relation"]
    assert source["byte_limit_reached"] is True
    assert source["bytes_scanned"] == mapped_end
    assert relation["unique_entry_end"] == len(raw) > mapped_end
    assert relation["anchor_containing_js_entries"] == 1
    assert max(row["context_end"] for row in relation["support_relations"]) == mapped_end
    assert all(
        row["context_end"] <= mapped_end and row["after_bytes"] == 0
        for row in relation["support_relations"]
    )
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0
    assert source["entry_prefix_observations"] == []


def test_numeric_anchor_relation_adds_no_io_and_exports_no_member_names_or_context(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    write_anchor_relation_archive(resources)
    path = resources / "app.asar"
    excluded = resources / "app.asar.unpacked"
    excluded.mkdir()
    (excluded / "private.js").write_bytes(b"PRIVATE_UNPACKED_DATA")
    original_open = Path.open
    original_map = codex_handoff.mmap.mmap
    opened, mapped = [], []

    def observe_open(target, *args, **kwargs):
        assert target == path
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    # The real reader runs; only OS resource creation is observed.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        report = bundled_plugin_lifecycle(bundle)
    assert opened == [path]
    assert mapped == [path.stat().st_size]
    relation = report["sources"][0]["entry_prefix_anchor_relation"]
    assert "private" not in json.dumps(relation)
    assert KNOWN_IMPORT.decode() not in json.dumps(relation)
    assert "PRIVATE_UNPACKED_DATA" not in json.dumps(report)
    assert report["sources"][0]["entry_prefix_capture"]["prefix_bytes_read"] == 0


def test_numeric_anchor_relation_reuses_all_sixteen_supports_without_affecting_context_budget(
    tmp_path,
):
    bundle, resources = resources_for(tmp_path)
    write_anchor_relation_archive(resources, rpc_count=16)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert len(source["references"]) == 16
    assert source["module_observations"] == []
    relation = source["entry_prefix_anchor_relation"]
    assert relation["anchor_containing_js_entries"] == 1
    assert len(relation["support_relations"]) == 16
    assert [row["reference_index"] for row in relation["support_relations"]] == list(range(16))
    assert source["entry_prefix_capture"]["containing_entry_count"] == 0
    assert source["entry_prefix_capture"]["reason"] == "no_containing_validated_js_entry"
    assert source["entry_prefix_capture"]["budget_omitted"] is False
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0
    assert source["entry_prefix_observations"] == []


def test_public_runtime_symbol_candidate_is_independent_of_old_loader_eligibility(tmp_path):
    bundle, resources = resources_for(tmp_path)
    producer = b"export const __rspack_esm_ids=[192380];export const __webpack_modules__={};"
    consumer = b"function register(chunk){return chunk.__rspack_esm_ids;}"
    write_loader_asar(resources, consumer, extras={"producer.js": producer})
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["loader_capture"]["reason"] == "no_prior_public_context"
    assert source["loader_capture"]["candidate_count"] is None
    capture = source["runtime_symbol_capture"]
    assert capture["symbol_count"] == 2
    assert capture["producer_prefix_count"] == 1
    assert capture["candidate_count"] == 1
    assert capture["logical_js_entries"] == 2
    assert capture["physical_ranges"] == capture["ranges_searched"] == 2
    assert capture["bytes_searched"] == len(producer) + len(consumer)
    assert capture["coverage_complete"] is True
    assert capture["captured_count"] == 1
    [observation] = source["runtime_symbol_observations"]
    assert observation["entry"]["relative_path"] == "public/loader.js"
    assert observation["context"] == consumer.decode()
    assert observation["status"] == "unresolved"
    assert observation["lexical_context_verified"] is False
    assert observation["runtime_binding_established"] is False
    assert observation["mapping_resolved"] is False
    assert observation["definitions_resolved"] is False
    assert report["runtime_symbol_capture"]["candidate_count"] == 1


@pytest.mark.parametrize(
    "body,producers,candidates",
    [
        (b"export const __rspack_esm_ids=[1];", 1, 0),
        (b" export const __rspack_esm_ids=[1];", 0, 1),
        (b"export  const __rspack_esm_ids=[1];", 0, 1),
        (b"/* __rspack_esm_ids */", 0, 1),
        (b'"__rspack_esm_ids"', 0, 1),
        (b"__rspack_esm_ids", 0, 1),
        (b"a__rspack_esm_ids", 0, 0),
        (b"$__rspack_esm_ids", 0, 0),
        (b"0__rspack_esm_ids", 0, 0),
        (b"__rspack_esm_ids_", 0, 0),
        (b"__rspack_esm_ids9", 0, 0),
        (b"__rspack_esm_ids$", 0, 0),
        (b"__RSPACK_ESM_IDS", 0, 0),
        ("π.__rspack_esm_ids;".encode(), 0, 1),
    ],
    ids=[
        "exact-entry-producer",
        "noninitial-export",
        "different-spacing",
        "comment-candidate",
        "string-candidate",
        "both-entry-boundaries",
        "leading-letter",
        "leading-dollar",
        "leading-digit",
        "trailing-underscore",
        "trailing-digit",
        "trailing-dollar",
        "case-sensitive",
        "utf8-before-symbol",
    ],
)
def test_runtime_symbol_classification_is_only_ascii_lexical_shape(
    tmp_path, body, producers, candidates
):
    bundle, resources = resources_for(tmp_path)
    start = write_prefix_archive(resources, body)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    capture = source["runtime_symbol_capture"]
    assert capture["symbol_count"] == producers + candidates
    assert capture["producer_prefix_count"] == producers
    assert capture["candidate_count"] == candidates
    assert capture["captured_count"] == candidates
    assert capture["lexical_context_verified"] is False
    if candidates:
        [observation] = source["runtime_symbol_observations"]
        assert observation["offset"] == start + body.index(b"__rspack_esm_ids")
        assert observation["context"] == body.decode()
        assert observation["runtime_binding_established"] is False
    else:
        assert source["runtime_symbol_observations"] == []
        assert capture["context_bytes_read"] == 0


@pytest.mark.parametrize("producer", [False, True], ids=["other-aliases", "producer-aliases"])
def test_runtime_symbol_physical_ranges_are_scanned_once_and_alias_paths_never_chosen(
    tmp_path, producer
):
    bundle, resources = resources_for(tmp_path)
    body = b"export const __rspack_esm_ids=[1];" if producer else b"chunk.__rspack_esm_ids;"
    write_prefix_archive(resources, body, aliases=3)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    capture = source["runtime_symbol_capture"]
    assert source["asar_header"]["packed_js_entries"] == capture["logical_js_entries"] == 3
    assert capture["physical_ranges"] == capture["ranges_searched"] == 1
    assert capture["bytes_searched"] == len(body)
    assert capture["symbol_count"] == 1
    assert capture["producer_prefix_count"] == int(producer)
    assert capture["candidate_count"] == int(not producer)
    assert capture["candidate_logical_entries"] == (None if producer else 3)
    assert capture["reason"] == (
        "absent_in_scanned_ranges" if producer else "ambiguous_entry_range"
    )
    assert capture["context_bytes_read"] == capture["captured_count"] == 0
    assert source["runtime_symbol_observations"] == []
    assert "relative_path" not in json.dumps(capture)


@pytest.mark.parametrize("layout", ["same-entry", "distinct-entries", "distinct-sources"])
def test_runtime_symbol_multiple_physical_candidates_never_choose_a_context(tmp_path, layout):
    bundle, resources = resources_for(tmp_path)
    body = b"chunk.__rspack_esm_ids;"
    if layout == "same-entry":
        write_prefix_archive(resources, body * 2)
    elif layout == "distinct-entries":
        write_loader_asar(resources, body, extras={"other.js": body})
    else:
        for index in range(3):
            write_prefix_archive(resources, body, name=f"{index}.asar")
    report = bundled_plugin_lifecycle(bundle)
    capture = report["runtime_symbol_capture"]
    assert capture["candidate_count"] == (3 if layout == "distinct-sources" else 2)
    assert capture["reason"] == "global_ambiguity"
    assert capture["ambiguous"] is True
    assert capture["captured_count"] == 0
    assert capture["context_bytes_read"] == (len(body) if layout == "distinct-sources" else 0)
    for index, source in enumerate(report["sources"]):
        assert source["runtime_symbol_observations"] == []
        assert source["runtime_symbol_capture"]["context_bytes_read"] == (
            len(body) if layout == "distinct-sources" and index == 0 else 0
        )
        assert source["runtime_symbol_capture"]["reason"] == "global_ambiguity"
        assert source["entry_prefix_capture"]["prefix_bytes_read"] == 0


def test_runtime_symbol_producers_across_sources_do_not_create_consumer_ambiguity(tmp_path):
    bundle, resources = resources_for(tmp_path)
    producer = b"export const __rspack_esm_ids=[192380];"
    for index in range(2):
        write_prefix_archive(resources, producer, name=f"{index}.asar")
    consumer = b"chunk.__rspack_esm_ids;"
    write_prefix_archive(resources, consumer, name="2.asar")
    report = bundled_plugin_lifecycle(bundle)
    assert report["runtime_symbol_capture"]["producer_prefix_count"] == 2
    assert report["runtime_symbol_capture"]["candidate_count"] == 1
    assert report["runtime_symbol_capture"]["captured_count"] == 1
    assert report["runtime_symbol_capture"]["context_bytes_read"] == len(consumer)


@pytest.mark.parametrize("priority", ["rpc", "modules", "loader", "entry-prefix"])
def test_runtime_symbol_cannot_displace_any_original_observation(tmp_path, priority):
    bundle, resources = resources_for(tmp_path)
    if priority == "rpc":
        body = entry_prefix_body(rpc_count=16)
    elif priority == "modules":
        body = public_loader_body(b"{}") + b"var modules={P27Z(e,t,n){}};"
    elif priority == "loader":
        body = public_loader_body()
    else:
        body = entry_prefix_body()
    body += b";chunk.__rspack_esm_ids;"
    write_prefix_archive(resources, body)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    prior_count = sum(
        len(source[name])
        for name in (
            "references",
            "module_observations",
            "loader_observations",
            "entry_prefix_observations",
        )
    )
    assert prior_count == 16
    assert source["runtime_symbol_capture"]["candidate_count"] == 1
    assert source["runtime_symbol_capture"]["reason"] == "observation_budget"
    assert source["runtime_symbol_capture"]["budget_omitted"] is True
    assert source["runtime_symbol_capture"]["context_bytes_read"] == 0
    assert source["runtime_symbol_observations"] == []


def test_runtime_symbol_has_one_separate_funded_window_after_original_entry_prefix(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body().replace(b"var modules={fGFs(e,t,n){}};", b"")
    body += b" " * 30000 + b"chunk.__rspack_esm_ids;" + b" " * 40000
    write_prefix_archive(resources, body)
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert len(source["references"]) == 14
    assert source["entry_prefix_capture"]["captured_count"] == 1
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert source["runtime_symbol_capture"]["captured_count"] == 1
    assert source["runtime_symbol_capture"]["context_bytes_read"] == 32768
    assert report["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert report["runtime_symbol_capture"]["context_bytes_read"] == 32768
    [observation] = source["runtime_symbol_observations"]
    assert observation["offset"] - observation["context_start"] == 16384
    assert (
        observation["context_start"]
        + observation["context_bytes"]
        - (observation["offset"] + observation["symbol_bytes"])
        <= 16384
    )
    assert observation["context_truncated"] is True


@pytest.mark.parametrize("damage", ["inside", "start", "end"])
def test_runtime_symbol_strict_utf8_has_no_replacement_or_second_read(tmp_path, damage):
    bundle, resources = resources_for(tmp_path)
    body = bytearray(b"a" * 19999 + b";__rspack_esm_ids;" + b"a" * 40000)
    window_start = 20000 - 16384
    if damage == "inside":
        body[10000] = 255
    elif damage == "start":
        body[window_start - 1 : window_start + 1] = "π".encode()
    else:
        body[window_start + 32767 : window_start + 32769] = "π".encode()
    write_prefix_archive(resources, bytes(body))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["runtime_symbol_capture"]["candidate_count"] == 1
    assert source["runtime_symbol_capture"]["reason"] == "context_utf8_unavailable"
    assert source["runtime_symbol_capture"]["context_bytes_read"] == 32768
    assert report["runtime_symbol_capture"]["context_bytes_read"] == 32768
    assert source["runtime_symbol_observations"] == []


@pytest.mark.parametrize("cut", ["candidate-context", "symbol-boundary", "before-symbol"])
def test_runtime_symbol_respects_existing_partial_mapping_and_unknown_identifier_boundary(
    tmp_path, cut
):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    _bundle, resources = resources_for(tmp_path)
    body = b" " * 200 + b"chunk.__rspack_esm_ids;" + b" " * 40000
    origin = write_prefix_archive(resources, body)
    symbol_start = body.index(b"__rspack_esm_ids")
    mapped_body = (
        300
        if cut == "candidate-context"
        else symbol_start + len(b"__rspack_esm_ids")
        if cut == "symbol-boundary"
        else 100
    )
    source = _plugin_source_references(resources, resources / "app.asar", origin + mapped_body)
    capture = source["runtime_symbol_capture"]
    assert capture["scan_performed"] is True
    assert capture["coverage_complete"] is False
    assert capture["bytes_searched"] == mapped_body
    assert capture["ranges_searched"] == 1
    assert capture["physical_ranges"] == 1
    assert capture["candidate_count"] == int(cut == "candidate-context")
    assert capture["boundary_omitted_count"] == int(cut == "symbol-boundary")
    if cut == "candidate-context":
        [observation] = source["runtime_symbol_observations"]
        assert observation["context_start"] == origin
        assert observation["context_bytes"] == mapped_body
        assert observation["context"].encode() == body[:mapped_body]
        assert observation["entry"]["size"] == len(body)
        assert observation["context_truncated"] is True
    else:
        assert capture["context_bytes_read"] == 0
        assert source["runtime_symbol_observations"] == []


@pytest.mark.parametrize("state", ["missing", "empty", "standalone", "invalid-index", "overlap"])
def test_runtime_symbol_missing_unsupported_and_unvalidated_sources_never_search(tmp_path, state):
    bundle, resources = resources_for(tmp_path)
    body = b"chunk.__rspack_esm_ids;"
    if state == "standalone":
        (resources / "public.js").write_bytes(body)
    elif state == "empty":
        (resources / "app.asar").write_bytes(b"")
    elif state == "invalid-index":
        (resources / "app.asar").write_bytes(
            canonical_asar({"files": {"../bad.js": {"offset": "0", "size": len(body)}}}, body)
        )
    elif state == "overlap":
        (resources / "app.asar").write_bytes(
            canonical_asar(
                {
                    "files": {
                        "one.js": {"offset": "0", "size": len(body)},
                        "two.js": {"offset": "1", "size": len(body) - 1},
                    }
                },
                body,
            )
        )
    report = bundled_plugin_lifecycle(bundle)
    assert report["runtime_symbol_capture"]["candidate_count"] is None
    assert report["runtime_symbol_capture"]["scan_performed"] is False
    assert report["runtime_symbol_capture"]["coverage_complete"] is False
    assert report["runtime_symbol_capture"]["context_bytes_read"] == 0
    for source in report["sources"]:
        assert source["runtime_symbol_observations"] == []
        assert source["runtime_symbol_capture"]["candidate_count"] is None
        assert source["runtime_symbol_capture"]["logical_js_entries"] is None


def test_runtime_symbol_zero_js_and_empty_js_ranges_have_complete_empty_scope(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = b"PRIVATE_NOT_JS __rspack_esm_ids"
    raw = canonical_asar(
        {
            "files": {
                "empty.js": {"offset": "0", "size": 0},
                "private.bin": {"offset": "0", "size": len(body)},
            }
        },
        body,
    )
    (resources / "app.asar").write_bytes(raw)
    report = bundled_plugin_lifecycle(bundle)
    capture = report["runtime_symbol_capture"]
    assert capture["logical_js_entries"] == 1
    assert capture["physical_ranges"] == capture["ranges_searched"] == 0
    assert capture["bytes_searched"] == capture["symbol_count"] == capture["candidate_count"] == 0
    assert capture["coverage_complete"] is True
    assert "PRIVATE_NOT_JS" not in json.dumps(report)


def test_runtime_symbol_reuses_single_open_map_parse_and_excludes_non_js_and_unpacked_payloads(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    body = b"chunk.__rspack_esm_ids;"
    secret = b"PRIVATE_NONJS __rspack_esm_ids"
    header = {
        "files": {
            "public.js": {"offset": "0", "size": len(body)},
            "shared.bin": {"offset": "0", "size": len(body)},
            "private.bin": {"offset": str(len(body)), "size": len(secret)},
            "unpacked.js": {"size": 1, "unpacked": True},
            "linked.js": {"link": "unpacked.js"},
        }
    }
    raw = canonical_asar(header, body + secret)
    path = resources / "app.asar"
    path.write_bytes(raw)
    original_open, original_map, original_json = Path.open, codex_handoff.mmap.mmap, json.loads
    opened, mapped, parsed = [], [], []

    def observe_open(target, *args, **kwargs):
        assert target == path
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    def observe_json(*args, **kwargs):
        parsed.append(1)
        return original_json(*args, **kwargs)

    # Forward real file/mapping/stdlib parser boundaries; never replace the observer or its data.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        boundary.setattr(codex_handoff.json, "loads", observe_json)
        report = bundled_plugin_lifecycle(bundle)
    assert opened == [path]
    assert mapped == [len(raw)]
    assert parsed == [1]
    [source] = report["sources"]
    capture = source["runtime_symbol_capture"]
    assert capture["logical_js_entries"] == 1
    assert capture["physical_ranges"] == 1
    assert capture["bytes_searched"] == len(body)
    assert capture["candidate_count"] == 1
    [observation] = source["runtime_symbol_observations"]
    assert observation["entry"]["relative_path"] == "public.js"
    assert observation["context"] == body.decode()
    assert "PRIVATE_NONJS" not in json.dumps(report)


def test_runtime_symbol_does_not_open_seventeenth_source_or_claim_complete_coverage(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    producer = b"export const __rspack_esm_ids=[192380];"
    for index in range(16):
        write_prefix_archive(resources, producer, name=f"{index:02}.asar")
    forbidden = resources / "16.asar"
    write_prefix_archive(resources, b"PRIVATE_17TH chunk.__rspack_esm_ids;", name=forbidden.name)
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != forbidden
        return original_open(target, *args, **kwargs)

    # The source-count boundary is observed at the real file open.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle)
    assert report["source_limit_reached"] is True
    assert len(report["sources"]) == 16
    assert report["runtime_symbol_capture"]["producer_prefix_count"] == 16
    assert report["runtime_symbol_capture"]["candidate_count"] == 0
    assert report["runtime_symbol_capture"]["bytes_searched"] == 16 * len(producer)
    assert report["runtime_symbol_capture"]["coverage_complete"] is False
    assert "PRIVATE_17TH" not in json.dumps(report)


def test_runtime_symbol_shared_real_byte_cap_never_scans_or_opens_later_payload(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    producer = b"export const __rspack_esm_ids=[192380];"
    payload_size = BYTE_LIMIT + 256
    framed_header = canonical_asar({"files": {"public.js": {"offset": "0", "size": payload_size}}})
    first = resources / "app.asar"
    with first.open("wb") as stream:
        stream.write(framed_header + producer)
        stream.seek(BYTE_LIMIT + 1)
        stream.write(b"PRIVATE_AFTER_MAP chunk.__rspack_esm_ids;")
        stream.truncate(len(framed_header) + payload_size)
    later = resources / "later.asar"
    write_prefix_archive(resources, b"PRIVATE_LATER chunk.__rspack_esm_ids;", name=later.name)
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != later
        return original_open(target, *args, **kwargs)

    # Use the actual shared 256 MiB budget with a sparse real file.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle)
    first_source, later_source = report["sources"]
    assert first_source["bytes_scanned"] == BYTE_LIMIT
    assert first_source["runtime_symbol_capture"]["bytes_searched"] == BYTE_LIMIT - len(
        framed_header
    )
    assert first_source["runtime_symbol_capture"]["producer_prefix_count"] == 1
    assert first_source["runtime_symbol_capture"]["candidate_count"] == 0
    assert first_source["runtime_symbol_capture"]["coverage_complete"] is False
    assert later_source["read_status"] == "byte_budget"
    assert later_source["runtime_symbol_capture"]["scan_performed"] is False
    assert later_source["runtime_symbol_capture"]["candidate_count"] is None
    assert report["runtime_symbol_capture"]["context_bytes_read"] == 0
    assert report["runtime_symbol_capture"]["coverage_complete"] is False
    assert "PRIVATE_AFTER_MAP" not in json.dumps(report)
    assert "PRIVATE_LATER" not in json.dumps(report)


def test_runtime_symbol_discard_preserves_existing_prefix_and_other_observations(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body().replace(b"var modules={fGFs(e,t,n){}};", b"")
    body += b" " * 30000 + b"chunk.__rspack_esm_ids;" + b" " * 40000
    write_prefix_archive(resources, body, name="0.asar")
    write_prefix_archive(resources, b"chunk.__rspack_esm_ids;", name="1.asar")
    report = bundled_plugin_lifecycle(bundle)
    first, second = report["sources"]
    assert report["runtime_symbol_capture"]["candidate_count"] == 2
    assert report["runtime_symbol_capture"]["captured_count"] == 0
    assert report["runtime_symbol_capture"]["context_bytes_read"] == 32768
    assert first["runtime_symbol_observations"] == second["runtime_symbol_observations"] == []
    assert first["entry_prefix_capture"]["captured_count"] == 1
    assert first["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert len(first["entry_prefix_observations"]) == 1
    assert len(first["references"]) == 14
    assert first["loader_capture"]["candidate_count"] == 0
    assert second["runtime_symbol_capture"]["context_bytes_read"] == 0


def member_runtime_body(*, hmr=False, receiver=b"x"):
    return (
        b"function install("
        + receiver
        + b"){"
        + (b"hotCheck(" + receiver + b".__rspack_esm_ids);" if hmr else b"")
        + b"var __rspack_esm_ids="
        + receiver
        + b".__rspack_esm_ids;"
        + b"for(var i=0;i<__rspack_esm_ids.length;i++){use(__rspack_esm_ids[i]);}}"
    )


@pytest.mark.parametrize("hmr", [False, True], ids=["normal", "two-hmr-uses"])
def test_runtime_member_query_captures_one_entry_covering_all_member_uses(tmp_path, hmr):
    bundle, resources = resources_for(tmp_path)
    body = member_runtime_body(hmr=hmr)
    origin = write_prefix_archive(resources, body)
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["runtime_symbol_capture"]["reason"] == "global_ambiguity"
    assert source["runtime_symbol_capture"]["context_bytes_read"] == 0
    capture = source["runtime_symbol_member_capture"]
    assert capture["dot_member_occurrence_count"] == 1 + int(hmr)
    assert capture["physical_candidate_entries"] == capture["logical_candidate_entries"] == 1
    assert capture["captured_count"] == 1
    assert capture["shared_runtime_context_bytes_read"] == len(body)
    [observation] = source["runtime_symbol_member_observations"]
    assert observation["span_start"] == origin + body.index(b".__rspack_esm_ids")
    assert observation["span_end"] == origin + body.rindex(b".__rspack_esm_ids") + 17
    assert observation["context"] == body.decode()
    assert observation["entry"]["relative_path"] == "public.js"
    assert observation["status"] == "unresolved"
    for field in (
        "lexical_context_verified",
        "runtime_binding_established",
        "mapping_resolved",
        "definitions_resolved",
    ):
        assert observation[field] is False
    assert report["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == len(body)


@pytest.mark.parametrize(
    "source,expected",
    [
        (b"local.__rspack_esm_ids;__rspack_esm_ids;", 1),
        (b"minifiedReceiver.__rspack_esm_ids;__rspack_esm_ids;", 1),
        (b"__rspack_esm_ids;__rspack_esm_ids.length;", 0),
        (b"__rspack_esm_ids;receiver. __rspack_esm_ids;", 0),
        (b'__rspack_esm_ids;receiver["__rspack_esm_ids"];', 0),
        (b"__rspack_esm_ids;/* receiver.__rspack_esm_ids */", 1),
        (b'__rspack_esm_ids;"receiver.__rspack_esm_ids";', 1),
        (b"__rspack_esm_ids;receiver.__rspack_esm_idsX;", 0),
    ],
    ids=[
        "receiver",
        "renamed-receiver",
        "bare-local",
        "spaced-dot",
        "bracket",
        "comment-unverified",
        "string-unverified",
        "identifier-near-name",
    ],
)
def test_runtime_member_query_is_exact_dot_shape_not_a_consumer_parser(tmp_path, source, expected):
    bundle, resources = resources_for(tmp_path)
    write_prefix_archive(resources, source)
    [report] = bundled_plugin_lifecycle(bundle)["sources"]
    capture = report["runtime_symbol_member_capture"]
    assert capture["dot_member_occurrence_count"] == expected
    assert capture["physical_candidate_entries"] == expected
    assert capture["captured_count"] == expected
    assert capture["lexical_context_verified"] is False
    assert capture["runtime_binding_established"] is False
    assert len(report["runtime_symbol_member_observations"]) == expected


def test_runtime_member_query_never_uses_dot_before_validated_js_entry(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = b"__rspack_esm_ids;__rspack_esm_ids;"
    raw = canonical_asar(
        {
            "files": {
                "before.bin": {"offset": "0", "size": 1},
                "public.js": {"offset": "1", "size": len(body)},
            }
        },
        b"." + body,
    )
    (resources / "app.asar").write_bytes(raw)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["runtime_symbol_capture"]["candidate_count"] == 2
    assert source["runtime_symbol_member_capture"]["dot_member_occurrence_count"] == 0
    assert source["runtime_symbol_member_observations"] == []


@pytest.mark.parametrize("aliases", [2, 3])
def test_runtime_member_counts_physical_positions_once_but_refuses_logical_aliases(
    tmp_path, aliases
):
    bundle, resources = resources_for(tmp_path)
    body = member_runtime_body(hmr=True)
    write_prefix_archive(resources, body, aliases=aliases)
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    capture = source["runtime_symbol_member_capture"]
    assert source["runtime_symbol_capture"]["bytes_searched"] == len(body)
    assert capture["dot_member_occurrence_count"] == 2
    assert capture["physical_candidate_entries"] == 1
    assert capture["logical_candidate_entries"] == aliases
    assert capture["reason"] == "ambiguous_entry_range"
    assert capture["span_start"] is capture["span_end"] is None
    assert capture["context_bytes_read"] == 0
    assert source["runtime_symbol_member_observations"] == []
    assert "relative_path" not in json.dumps(capture)


@pytest.mark.parametrize("layout", ["one-source-two-entries", "two-sources", "three-sources"])
def test_runtime_member_multiple_entries_discard_only_new_provisional_window(tmp_path, layout):
    bundle, resources = resources_for(tmp_path)
    body = member_runtime_body(hmr=True)
    if layout == "one-source-two-entries":
        write_loader_asar(resources, body, extras={"other.js": body})
        count = 2
    else:
        count = 2 if layout == "two-sources" else 3
        for index in range(count):
            write_prefix_archive(resources, body, name=f"{index}.asar")
    report = bundled_plugin_lifecycle(bundle)
    capture = report["runtime_symbol_member_capture"]
    assert capture["dot_member_occurrence_count"] == 2 * count
    assert capture["physical_candidate_entries"] == capture["logical_candidate_entries"] == count
    assert capture["reason"] == "global_entry_ambiguity"
    assert capture["span_start"] is capture["span_end"] is None
    assert capture["captured_count"] == 0
    assert capture["context_bytes_read"] == (0 if layout == "one-source-two-entries" else len(body))
    assert report["runtime_symbol_capture"]["context_bytes_read"] == 0
    for index, source in enumerate(report["sources"]):
        assert source["runtime_symbol_member_observations"] == []
        assert source["runtime_symbol_member_capture"]["context_bytes_read"] == (
            len(body) if layout != "one-source-two-entries" and index == 0 else 0
        )


@pytest.mark.parametrize("length", [36, 32767, 32768, 32769])
def test_runtime_member_window_covers_entire_deterministic_span_or_refuses(tmp_path, length):
    bundle, resources = resources_for(tmp_path)
    body = b" " * 20000 + b"x.__rspack_esm_ids;" + b" " * (length - 36)
    body += b"y.__rspack_esm_ids;" + b" " * 40000
    origin = write_prefix_archive(resources, body)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    capture = source["runtime_symbol_member_capture"]
    span_start = origin + body.index(b".__rspack_esm_ids")
    span_end = origin + body.rindex(b".__rspack_esm_ids") + 17
    assert span_end - span_start == length
    assert capture["span_start"] == span_start
    assert capture["span_end"] == span_end
    assert capture["dot_member_occurrence_count"] == 2
    if length > 32768:
        assert capture["reason"] == "span_limit"
        assert capture["context_bytes_read"] == 0
        assert source["runtime_symbol_member_observations"] == []
    else:
        [observation] = source["runtime_symbol_member_observations"]
        remaining = 32768 - length
        before = min(16384, remaining // 2)
        after = min(16384, remaining - before)
        assert observation["context_start"] == span_start - before
        assert observation["context_bytes"] == 32768
        assert observation["context_start"] + observation["context_bytes"] == span_end + after
        assert observation["context"].count(".__rspack_esm_ids") == 2
        assert capture["shared_runtime_context_bytes_read"] == 32768


@pytest.mark.parametrize("damage", ["inside", "start", "end"])
def test_runtime_member_strict_utf8_fails_once_without_shifting_window(tmp_path, damage):
    bundle, resources = resources_for(tmp_path)
    body = bytearray(b" " * 20000 + member_runtime_body() + b" " * 40000)
    span_start = body.index(b".__rspack_esm_ids")
    before = (32768 - 17) // 2
    start = span_start - before
    if damage == "inside":
        body[10000] = 255
    elif damage == "start":
        body[start - 1 : start + 1] = "π".encode()
    else:
        body[start + 32767 : start + 32769] = "π".encode()
    write_prefix_archive(resources, bytes(body))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["runtime_symbol_member_capture"]["reason"] == "context_utf8_unavailable"
    assert source["runtime_symbol_member_capture"]["context_bytes_read"] == 32768
    assert report["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 32768
    assert source["runtime_symbol_member_observations"] == []
    assert report["runtime_symbol_capture"]["context_bytes_read"] == 0


@pytest.mark.parametrize("failed_utf8", [False, True], ids=["discarded-broad", "failed-broad-utf8"])
def test_runtime_member_never_reads_after_any_prior_broad_window(tmp_path, failed_utf8):
    bundle, resources = resources_for(tmp_path)
    first = b"__rspack_esm_ids;" + (b"\xff" if failed_utf8 else b"")
    write_prefix_archive(resources, first, name="0.asar")
    write_prefix_archive(resources, member_runtime_body(), name="1.asar")
    report = bundled_plugin_lifecycle(bundle)
    zero, one = report["sources"]
    assert report["runtime_symbol_capture"]["context_bytes_read"] == len(first)
    assert report["runtime_symbol_capture"]["reason"] == "global_ambiguity"
    assert zero["runtime_symbol_observations"] == []
    assert one["runtime_symbol_member_capture"]["reason"] == "runtime_window_already_read"
    assert report["runtime_symbol_member_capture"]["context_bytes_read"] == 0
    assert report["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == len(
        first
    )
    assert all(source["runtime_symbol_member_observations"] == [] for source in report["sources"])


def test_runtime_member_does_not_bypass_broad_unique_candidate_even_when_unread(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body(rpc_count=16) + b"x.__rspack_esm_ids;"
    write_prefix_archive(resources, body)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["runtime_symbol_capture"]["candidate_count"] == 1
    assert source["runtime_symbol_capture"]["context_bytes_read"] == 0
    assert source["runtime_symbol_member_capture"]["reason"] == "broad_ambiguity_required"
    assert source["runtime_symbol_member_observations"] == []


@pytest.mark.parametrize("priority", ["rpc", "modules", "loader", "entry-prefix"])
def test_runtime_member_is_last_priority_after_every_original_array(tmp_path, priority):
    bundle, resources = resources_for(tmp_path)
    body = (
        entry_prefix_body(rpc_count=16)
        if priority == "rpc"
        else public_loader_body(b"{}") + b"var m={P27Z(e,t,n){}};"
        if priority == "modules"
        else public_loader_body()
        if priority == "loader"
        else entry_prefix_body()
    )
    write_prefix_archive(resources, body + member_runtime_body())
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert (
        sum(
            len(source[key])
            for key in (
                "references",
                "module_observations",
                "loader_observations",
                "entry_prefix_observations",
                "runtime_symbol_observations",
            )
        )
        == 16
    )
    assert source["runtime_symbol_member_capture"]["reason"] == "observation_budget"
    assert source["runtime_symbol_member_capture"]["budget_omitted"] is True
    assert source["runtime_symbol_member_capture"]["context_bytes_read"] == 0
    assert source["runtime_symbol_member_observations"] == []


def test_runtime_member_shared_runtime_budget_remains_separate_from_entry_prefix(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body().replace(b"var modules={fGFs(e,t,n){}};", b"")
    body += b" " * 30000 + member_runtime_body() + b" " * 40000
    write_prefix_archive(resources, body)
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["entry_prefix_capture"]["captured_count"] == 1
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert source["runtime_symbol_capture"]["context_bytes_read"] == 0
    assert source["runtime_symbol_member_capture"]["captured_count"] == 1
    assert source["runtime_symbol_member_capture"]["context_bytes_read"] == 32768
    assert report["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 32768
    assert (
        len(source["references"])
        + len(source["entry_prefix_observations"])
        + len(source["runtime_symbol_member_observations"])
        == 16
    )


def test_runtime_member_never_reopens_earlier_map_when_broad_ambiguity_arrives_later(tmp_path):
    bundle, resources = resources_for(tmp_path)
    first = entry_prefix_body(rpc_count=16) + b"x.__rspack_esm_ids;"
    write_prefix_archive(resources, first, name="0.asar")
    write_prefix_archive(resources, b"__rspack_esm_ids;__rspack_esm_ids;", name="1.asar")
    report = bundled_plugin_lifecycle(bundle)
    assert report["runtime_symbol_member_capture"]["physical_candidate_entries"] == 1
    assert report["runtime_symbol_member_capture"]["reason"] == "candidate_map_unavailable"
    assert report["runtime_symbol_member_capture"]["context_bytes_read"] == 0
    assert report["runtime_symbol_capture"]["context_bytes_read"] == 0
    assert all(source["runtime_symbol_member_observations"] == [] for source in report["sources"])


def test_runtime_member_partial_map_clips_context_and_exposes_only_observed_span(tmp_path):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    _bundle, resources = resources_for(tmp_path)
    base = b" " * 200 + member_runtime_body(hmr=True)
    body = base + b" " * 40000
    origin = write_prefix_archive(resources, body)
    source = _plugin_source_references(resources, resources / "app.asar", origin + len(base) + 5)
    capture = source["runtime_symbol_member_capture"]
    assert capture["dot_member_occurrence_count"] == 2
    assert capture["coverage_complete"] is False
    assert capture["captured_count"] == 1
    [observation] = source["runtime_symbol_member_observations"]
    assert observation["context_start"] == origin
    assert observation["context"].encode() == body[: len(base) + 5]
    assert observation["span_end"] < origin + len(base) + 5
    assert observation["context_truncated"] is True


@pytest.mark.parametrize("state", ["missing", "empty", "standalone", "invalid-index", "overlap"])
def test_runtime_member_unavailable_or_refused_indexes_never_select_context(tmp_path, state):
    bundle, resources = resources_for(tmp_path)
    body = member_runtime_body()
    if state == "standalone":
        (resources / "public.js").write_bytes(body)
    elif state == "empty":
        (resources / "app.asar").write_bytes(b"")
    elif state in ("invalid-index", "overlap"):
        files = {"public.js": {"offset": "0", "size": len(body)}}
        if state == "invalid-index":
            files["../unsafe.js"] = files.pop("public.js")
        else:
            files["overlap.js"] = {"offset": "1", "size": len(body) - 1}
        (resources / "app.asar").write_bytes(canonical_asar({"files": files}, body))
    report = bundled_plugin_lifecycle(bundle)
    assert report["runtime_symbol_member_capture"]["scan_performed"] is False
    assert report["runtime_symbol_member_capture"]["dot_member_occurrence_count"] is None
    assert report["runtime_symbol_member_capture"]["context_bytes_read"] == 0
    for source in report["sources"]:
        assert source["runtime_symbol_member_observations"] == []


def test_runtime_member_reuses_one_open_map_parse_and_never_reads_excluded_payloads(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    body = member_runtime_body(hmr=True)
    private = b"PRIVATE_EXCLUDED_MEMBER receiver.__rspack_esm_ids;"
    header = {
        "files": {
            "public.js": {"offset": "0", "size": len(body)},
            "shared.bin": {"offset": "0", "size": len(body)},
            "private.bin": {"offset": str(len(body)), "size": len(private)},
            "unpacked.js": {"size": 1, "unpacked": True},
            "linked.js": {"link": "unpacked.js"},
        }
    }
    raw = canonical_asar(header, body + private)
    path = resources / "app.asar"
    path.write_bytes(raw)
    original_open, original_map, original_json = Path.open, codex_handoff.mmap.mmap, json.loads
    opened, mapped, parsed = [], [], []

    def observe_open(target, *args, **kwargs):
        assert target == path
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    def observe_json(*args, **kwargs):
        parsed.append(1)
        return original_json(*args, **kwargs)

    # Forward real OS/stdlib boundaries; retain the actual observer, data and parser.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        boundary.setattr(codex_handoff.json, "loads", observe_json)
        report = bundled_plugin_lifecycle(bundle)
    assert opened == [path]
    assert mapped == [len(raw)]
    assert parsed == [1]
    [source] = report["sources"]
    assert source["runtime_symbol_member_capture"]["dot_member_occurrence_count"] == 2
    assert source["runtime_symbol_member_capture"]["logical_candidate_entries"] == 1
    [observation] = source["runtime_symbol_member_observations"]
    assert observation["context"] == body.decode()
    assert observation["entry"]["relative_path"] == "public.js"
    assert "PRIVATE_EXCLUDED_MEMBER" not in json.dumps(report)


def test_runtime_member_source_cap_excludes_seventeenth_payload_without_new_reads(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    for index in range(16):
        write_prefix_archive(
            resources, b"export const __rspack_esm_ids=[1];", name=f"{index:02}.asar"
        )
    forbidden = resources / "16.asar"
    write_prefix_archive(
        resources, b"PRIVATE_17TH_MEMBER;" + member_runtime_body(), name=forbidden.name
    )
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != forbidden
        return original_open(target, *args, **kwargs)

    # Observe the actual source-count boundary without replacing discovery.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle)
    assert report["source_limit_reached"] is True
    assert report["runtime_symbol_member_capture"]["dot_member_occurrence_count"] == 0
    assert report["runtime_symbol_member_capture"]["coverage_complete"] is False
    assert report["runtime_symbol_member_capture"]["context_bytes_read"] == 0
    assert "PRIVATE_17TH_MEMBER" not in json.dumps(report)


def test_runtime_member_inventory_refusal_cannot_report_complete_or_invent_zero_matches(tmp_path):
    bundle, resources = resources_for(tmp_path)
    for index in range(20001):
        (resources / f"public-asset-{index:05}.txt").touch()
    report = bundled_plugin_lifecycle(bundle)
    assert report["discovery_truncated"] is True
    assert report["sources"] == []
    capture = report["runtime_symbol_member_capture"]
    assert capture["dot_member_occurrence_count"] is None
    assert capture["scan_performed"] is False
    assert capture["coverage_complete"] is False
    assert capture["reason"] == "not_scanned"


def test_runtime_member_actual_shared_map_cap_leaves_unread_payload_and_source_unknown(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    framed = canonical_asar({"files": {"public.js": {"offset": "0", "size": BYTE_LIMIT + 256}}})
    path = resources / "app.asar"
    with path.open("wb") as stream:
        stream.write(framed + b"export const __rspack_esm_ids=[1];")
        stream.seek(BYTE_LIMIT + 1)
        stream.write(b"PRIVATE_OUTSIDE_MAP_MEMBER;" + member_runtime_body())
        stream.truncate(len(framed) + BYTE_LIMIT + 256)
    later = resources / "later.asar"
    write_prefix_archive(
        resources, b"PRIVATE_LATER_MEMBER;" + member_runtime_body(), name=later.name
    )
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != later
        return original_open(target, *args, **kwargs)

    # Exercise the unchanged real shared byte budget using a sparse archive.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle)
    first, second = report["sources"]
    assert first["bytes_scanned"] == BYTE_LIMIT
    assert first["runtime_symbol_member_capture"]["dot_member_occurrence_count"] == 0
    assert first["runtime_symbol_member_capture"]["coverage_complete"] is False
    assert second["read_status"] == "byte_budget"
    assert second["runtime_symbol_member_capture"]["dot_member_occurrence_count"] is None
    assert report["runtime_symbol_member_capture"]["coverage_complete"] is False
    assert report["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    assert "PRIVATE_OUTSIDE_MAP_MEMBER" not in json.dumps(report)
    assert "PRIVATE_LATER_MEMBER" not in json.dumps(report)


def test_runtime_member_later_ambiguity_preserves_original_entry_prefix(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body().replace(b"var modules={fGFs(e,t,n){}};", b"")
    body += b" " * 30000 + member_runtime_body() + b" " * 40000
    write_prefix_archive(resources, body, name="0.asar")
    write_prefix_archive(resources, member_runtime_body(), name="1.asar")
    report = bundled_plugin_lifecycle(bundle)
    first, second = report["sources"]
    assert report["runtime_symbol_member_capture"]["reason"] == "global_entry_ambiguity"
    assert report["runtime_symbol_member_capture"]["captured_count"] == 0
    assert report["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 32768
    assert (
        first["runtime_symbol_member_observations"]
        == second["runtime_symbol_member_observations"]
        == []
    )
    assert second["runtime_symbol_member_capture"]["context_bytes_read"] == 0
    assert len(first["entry_prefix_observations"]) == 1
    assert first["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert len(first["references"]) == 14
    assert first["runtime_symbol_capture"]["context_bytes_read"] == 0


def write_coquery_archive(resources, contents, *, aliases=None, filename="app.asar"):
    files, offsets, payload = {}, {}, b""
    for name, body in contents.items():
        offsets[name] = len(payload)
        files[name] = {"offset": str(len(payload)), "size": len(body)}
        payload += body
    for alias, target in (aliases or {}).items():
        files[alias] = dict(files[target])
    raw = canonical_asar({"files": files}, payload)
    (resources / filename).write_bytes(raw)
    origin = len(raw) - len(payload)
    return {name: origin + offset for name, offset in offsets.items()}


@pytest.mark.parametrize("hmr", [False, True], ids=["four-member-entries", "selected-hmr-entry"])
def test_runtime_key_coquery_selects_one_entry_without_changing_old_ambiguities(tmp_path, hmr):
    bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body(hmr=hmr) + b";var map={525659:'public-chunk'};"
    contents = {
        "other-a.js": member_runtime_body(),
        "target.js": selected,
        "other-b.js": member_runtime_body(),
        "other-c.js": member_runtime_body(),
    }
    starts = write_coquery_archive(resources, contents)
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["runtime_symbol_capture"]["reason"] == "global_ambiguity"
    assert source["runtime_symbol_capture"]["context_bytes_read"] == 0
    assert source["runtime_symbol_member_capture"]["reason"] == "global_entry_ambiguity"
    assert source["runtime_symbol_member_capture"]["dot_member_occurrence_count"] == 4 + int(hmr)
    assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    capture = source["runtime_symbol_key_capture"]
    assert capture["key_occurrence_count"] == 1
    assert capture["physical_candidate_entries"] == capture["logical_candidate_entries"] == 1
    assert capture["member_occurrence_count"] == 1 + int(hmr)
    assert capture["ranges_searched"] == 4
    assert capture["bytes_searched"] == sum(map(len, contents.values()))
    [observation] = source["runtime_symbol_key_observations"]
    assert observation["entry"]["relative_path"] == "target.js"
    assert observation["context"] == selected.decode()
    assert observation["member_occurrence_count"] == 1 + int(hmr)
    assert observation["member_span_start"] == starts["target.js"] + selected.index(
        b".__rspack_esm_ids"
    )
    assert (
        observation["member_span_end"]
        == starts["target.js"] + selected.rindex(b".__rspack_esm_ids") + 17
    )
    assert observation["member_span_in_context"] is True
    assert capture["total_runtime_context_bytes_read"] == len(selected)
    assert report["runtime_symbol_key_capture"]["total_runtime_context_bytes_read"] == len(selected)
    assert observation["status"] == "unresolved"
    for key in (
        "lexical_context_verified",
        "runtime_binding_established",
        "mapping_resolved",
        "definitions_resolved",
    ):
        assert observation[key] is False


def coquery_contents(selected, *, other_count=3):
    return {
        "candidate.js": selected,
        **{f"other-{i}.js": member_runtime_body() for i in range(other_count)},
    }


@pytest.mark.parametrize(
    "key_source,expected",
    [
        (b"{525659:1}", 1),
        (b"{'525659':1}", 1),
        (b'{"525659":1}', 1),
        (b"{5256590:1}", 0),
        (b"{[525659]:1}", 0),
        (b"call(525659)", 0),
        (b"{'525659\":1}", 0),
        (b"{0x8055b:1}", 0),
        (b"/* {525659:1} */", 1),
        (b'"{525659:1}"', 1),
    ],
    ids=[
        "decimal",
        "single",
        "double",
        "near-id",
        "computed",
        "call",
        "mismatched",
        "hex",
        "comment-unverified",
        "string-unverified",
    ],
)
def test_runtime_key_query_reuses_exact_property_grammar_without_parsing(
    tmp_path, key_source, expected
):
    bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body() + b";" + key_source
    write_coquery_archive(resources, coquery_contents(selected))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    capture = source["runtime_symbol_key_capture"]
    assert capture["key_occurrence_count"] == expected
    assert capture["captured_count"] == expected
    assert capture["ranges_searched"] == 4
    assert capture["lexical_context_verified"] is False
    if expected:
        [observation] = source["runtime_symbol_key_observations"]
        assert observation["context"] == selected.decode()
        assert observation["key_span_end"] - observation["key_span_start"] == (
            8 if key_source.startswith((b"{'", b'{"')) else 6
        )
    else:
        assert capture["reason"] == "target_key_absent_in_scanned_member_ranges"
        assert capture["member_occurrence_count"] is None
        assert capture["member_span_start"] is capture["key_span_start"] is None
        assert source["runtime_symbol_key_observations"] == []


@pytest.mark.parametrize("spaces", [0, 64, 65])
def test_runtime_key_query_retains_existing_property_whitespace_caps(tmp_path, spaces):
    bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body() + b";{" + b" " * spaces + b"525659" + b" " * spaces + b":1}"
    write_coquery_archive(resources, coquery_contents(selected))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["runtime_symbol_key_capture"]["key_occurrence_count"] == int(spaces <= 64)
    assert source["runtime_symbol_key_capture"]["captured_count"] == int(spaces <= 64)


@pytest.mark.parametrize("hmr", [False, True])
def test_runtime_key_short_context_is_valid_with_far_away_selected_members(tmp_path, hmr):
    bundle, resources = resources_for(tmp_path)
    selected = (
        member_runtime_body(hmr=hmr)
        + b" " * 100000
        + b";var map={'525659':'public'};"
        + b" " * 40000
    )
    starts = write_coquery_archive(resources, coquery_contents(selected))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    [observation] = source["runtime_symbol_key_observations"]
    assert observation["context_bytes"] == 32768
    assert observation["member_span_in_context"] is False
    assert "__rspack_esm_ids" not in observation["context"]
    assert "'525659'" in observation["context"]
    assert observation["member_occurrence_count"] == 1 + int(hmr)
    assert observation["member_span_start"] == starts["candidate.js"] + selected.index(
        b".__rspack_esm_ids"
    )
    assert (
        observation["member_span_end"]
        == starts["candidate.js"] + selected.rindex(b".__rspack_esm_ids") + 17
    )
    assert source["runtime_symbol_key_capture"]["member_occurrence_count"] == 1 + int(hmr)
    assert source["runtime_symbol_member_capture"]["dot_member_occurrence_count"] == 4 + int(hmr)
    assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    assert source["runtime_symbol_key_capture"]["total_runtime_context_bytes_read"] == 32768


@pytest.mark.parametrize("length", [16, 32767, 32768, 32769])
def test_runtime_key_context_covers_all_key_tokens_or_refuses_full_span(tmp_path, length):
    bundle, resources = resources_for(tmp_path)
    empty = b'{525659:"",525659:2}'
    minimum = empty.rindex(b"525659") + 6 - empty.index(b"525659")
    key_source = b'{525659:"' + b"a" * (length - minimum) + b'",525659:2}'
    selected = member_runtime_body() + b" " * 20000 + key_source + b" " * 40000
    starts = write_coquery_archive(resources, coquery_contents(selected))
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    capture = source["runtime_symbol_key_capture"]
    start = starts["candidate.js"] + selected.index(b"525659")
    end = starts["candidate.js"] + selected.rindex(b"525659") + 6
    assert end - start == length
    assert capture["key_occurrence_count"] == 2
    assert capture["key_span_start"] == start
    assert capture["key_span_end"] == end
    if length > 32768:
        assert capture["reason"] == "key_span_limit"
        assert capture["context_bytes_read"] == 0
        assert source["runtime_symbol_key_observations"] == []
    else:
        [observation] = source["runtime_symbol_key_observations"]
        before = (32768 - length) // 2
        after = 32768 - length - before
        assert observation["context_start"] == start - before
        assert observation["context_start"] + observation["context_bytes"] == end + after
        assert observation["context_bytes"] == 32768
        assert observation["context"].count("525659") == 2


@pytest.mark.parametrize("aliases", [2, 3])
def test_runtime_key_aliases_search_once_but_never_select_a_logical_identity(tmp_path, aliases):
    bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body(hmr=True) + b";var m={525659:1};"
    contents = coquery_contents(selected)
    write_coquery_archive(
        resources, contents, aliases={f"alias-{i}.js": "candidate.js" for i in range(1, aliases)}
    )
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    capture = source["runtime_symbol_key_capture"]
    assert capture["key_occurrence_count"] == 1
    assert capture["physical_candidate_entries"] == 1
    assert capture["logical_candidate_entries"] == aliases
    assert capture["ranges_searched"] == 4
    assert capture["bytes_searched"] == sum(map(len, contents.values()))
    assert capture["reason"] == "ambiguous_entry_range"
    assert capture["member_occurrence_count"] is None
    assert capture["key_span_start"] is capture["member_span_start"] is None
    assert capture["context_bytes_read"] == 0
    assert source["runtime_symbol_key_observations"] == []
    assert "relative_path" not in json.dumps(capture)


@pytest.mark.parametrize("layout", ["one-source", "two-sources", "three-sources"])
def test_runtime_key_multiple_cooccurrence_entries_discard_only_new_window(tmp_path, layout):
    bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body() + b";var m={525659:1};"
    if layout == "one-source":
        contents = coquery_contents(selected)
        contents["other-0.js"] = selected
        write_coquery_archive(resources, contents)
        count = 2
    else:
        count = 2 if layout == "two-sources" else 3
        for index in range(count):
            write_coquery_archive(resources, coquery_contents(selected), filename=f"{index}.asar")
    report = bundled_plugin_lifecycle(bundle)
    capture = report["runtime_symbol_key_capture"]
    assert capture["key_occurrence_count"] == count
    assert capture["physical_candidate_entries"] == capture["logical_candidate_entries"] == count
    assert capture["reason"] == "global_entry_ambiguity"
    assert capture["key_span_start"] is capture["member_span_start"] is None
    assert capture["member_occurrence_count"] is None
    assert capture["context_bytes_read"] == (0 if layout == "one-source" else len(selected))
    assert capture["captured_count"] == 0
    assert report["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    for index, source in enumerate(report["sources"]):
        assert source["runtime_symbol_key_observations"] == []
        assert source["runtime_symbol_key_capture"]["context_bytes_read"] == (
            len(selected) if layout != "one-source" and index == 0 else 0
        )


@pytest.mark.parametrize("stage", ["broad", "member"])
@pytest.mark.parametrize("invalid_utf8", [False, True], ids=["later-discarded", "failed-utf8"])
def test_runtime_key_never_reads_after_any_prior_old_runtime_window(tmp_path, stage, invalid_utf8):
    bundle, resources = resources_for(tmp_path)
    old_body = (b"__rspack_esm_ids;" if stage == "broad" else member_runtime_body()) + (
        b"\xff" if invalid_utf8 else b""
    )
    write_prefix_archive(resources, old_body, name="0.asar")
    selected = member_runtime_body() + b";var m={525659:1};"
    write_coquery_archive(resources, coquery_contents(selected), filename="1.asar")
    report = bundled_plugin_lifecycle(bundle)
    assert report["runtime_symbol_key_capture"]["context_bytes_read"] == 0
    assert report["runtime_symbol_key_capture"]["total_runtime_context_bytes_read"] == len(old_body)
    assert (
        report["sources"][1]["runtime_symbol_key_capture"]["reason"]
        == "runtime_window_already_read"
    )
    assert report["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == len(
        old_body
    )
    assert all(source["runtime_symbol_key_observations"] == [] for source in report["sources"])


@pytest.mark.parametrize("priority", ["rpc", "modules", "loader", "entry-prefix"])
def test_runtime_key_cannot_displace_any_original_observation(tmp_path, priority):
    bundle, resources = resources_for(tmp_path)
    base = (
        entry_prefix_body(rpc_count=16)
        if priority == "rpc"
        else public_loader_body(b"{}") + b"var m={P27Z(e,t,n){}};"
        if priority == "modules"
        else public_loader_body()
        if priority == "loader"
        else entry_prefix_body()
    )
    selected = base + member_runtime_body() + b";var map={525659:1};"
    if priority == "loader":
        selected = base + member_runtime_body()
        selected += b" " * (60000 - len(selected))
    contents = coquery_contents(selected)
    if priority == "entry-prefix":
        baseline = entry_prefix_body()
        contents = coquery_contents(member_runtime_body() + b";var map={525659:1};")
        contents["baseline.js"] = baseline + b" " * (60000 - len(baseline))
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert (
        sum(
            len(source[name])
            for name in (
                "references",
                "module_observations",
                "loader_observations",
                "entry_prefix_observations",
                "runtime_symbol_observations",
                "runtime_symbol_member_observations",
            )
        )
        == 16
    )
    if priority == "entry-prefix":
        assert len(source["entry_prefix_observations"]) == 1
        assert source["loader_observations"] == []
    assert source["runtime_symbol_key_capture"]["reason"] == "observation_budget"
    assert source["runtime_symbol_key_capture"]["budget_omitted"] is True
    assert source["runtime_symbol_key_capture"]["context_bytes_read"] == 0
    assert source["runtime_symbol_key_observations"] == []


@pytest.mark.parametrize("form", ["hoisted", "literal", "ternary", "direct-id"])
def test_runtime_key_scoped_zero_never_searches_hoisted_or_other_resolver_forms(tmp_path, form):
    bundle, resources = resources_for(tmp_path)
    suffix = {
        "hoisted": b"",
        "literal": b";function u(){return 'public.js'}",
        "ternary": b";function u(id){return id===525659?'public.js':'other.js'}",
        "direct-id": b";function u(id){return id+'.js'}",
    }[form]
    contents = coquery_contents(member_runtime_body() + suffix)
    if form == "hoisted":
        contents["hoisted.js"] = b"PRIVATE_NONMEMBER_MAP;var m={525659:1};"
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    capture = source["runtime_symbol_key_capture"]
    assert capture["key_occurrence_count"] == 0
    assert capture["ranges_searched"] == 4
    assert capture["bytes_searched"] == sum(
        len(body) for name, body in contents.items() if name != "hoisted.js"
    )
    assert capture["reason"] == "target_key_absent_in_scanned_member_ranges"
    assert capture["context_bytes_read"] == 0
    assert source["runtime_symbol_key_observations"] == []
    assert "PRIVATE_NONMEMBER_MAP" not in json.dumps(source)


@pytest.mark.parametrize("damage", ["inside", "start", "end"])
def test_runtime_key_strict_utf8_never_shifts_or_retries_a_failed_window(tmp_path, damage):
    bundle, resources = resources_for(tmp_path)
    selected = bytearray(
        member_runtime_body() + b" " * 20000 + b";var m={525659:1};" + b" " * 40000
    )
    start = selected.index(b"525659") - (32768 - 6) // 2
    if damage == "inside":
        selected[10000] = 255
    elif damage == "start":
        selected[start - 1 : start + 1] = "π".encode()
    else:
        selected[start + 32767 : start + 32769] = "π".encode()
    write_coquery_archive(resources, coquery_contents(bytes(selected)))
    report = bundled_plugin_lifecycle(bundle)
    [source] = report["sources"]
    assert source["runtime_symbol_key_capture"]["reason"] == "context_utf8_unavailable"
    assert source["runtime_symbol_key_capture"]["context_bytes_read"] == 32768
    assert report["runtime_symbol_key_capture"]["total_runtime_context_bytes_read"] == 32768
    assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    assert source["runtime_symbol_key_observations"] == []


@pytest.mark.parametrize("cut_key", [False, True], ids=["key-context-clipped", "colon-unavailable"])
def test_runtime_key_partial_map_retains_observed_tokens_and_scoped_unknowns(tmp_path, cut_key):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    _bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body() + b" " * 1000 + b";var m={525659:1};" + b" " * 40000
    contents = {f"other-{i}.js": member_runtime_body() for i in range(3)}
    contents["candidate.js"] = selected
    starts = write_coquery_archive(resources, contents)
    mapped_selected = selected.index(b"525659") + 6 if cut_key else 3000
    source = _plugin_source_references(
        resources, resources / "app.asar", starts["candidate.js"] + mapped_selected
    )
    capture = source["runtime_symbol_key_capture"]
    assert source["runtime_symbol_member_capture"]["physical_candidate_entries"] == 4
    assert capture["coverage_complete"] is False
    assert capture["ranges_searched"] == 4
    assert capture["key_occurrence_count"] == int(not cut_key)
    if cut_key:
        assert capture["context_bytes_read"] == 0
        assert capture["reason"] == "target_key_absent_in_scanned_member_ranges"
    else:
        [observation] = source["runtime_symbol_key_observations"]
        assert observation["context_start"] == starts["candidate.js"]
        assert observation["context_bytes"] == mapped_selected
        assert observation["context"].encode() == selected[:mapped_selected]
        assert (
            observation["key_span_end"]
            <= observation["context_start"] + observation["context_bytes"]
        )
        assert observation["context_truncated"] is True


def test_runtime_key_requires_both_old_ambiguities_even_when_all_old_reads_are_zero(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body(rpc_count=16) + member_runtime_body() + b";var m={525659:1};"
    write_coquery_archive(resources, {"candidate.js": body})
    [source] = bundled_plugin_lifecycle(bundle)["sources"]
    assert source["runtime_symbol_capture"]["candidate_count"] > 1
    assert source["runtime_symbol_member_capture"]["physical_candidate_entries"] == 1
    assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    assert source["runtime_symbol_key_capture"]["reason"] == "old_ambiguities_required"
    assert source["runtime_symbol_key_observations"] == []


def test_runtime_key_unavailable_earlier_map_is_not_reopened_when_old_counts_increase(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body(rpc_count=16) + member_runtime_body() + b";var m={525659:1};"
    write_coquery_archive(resources, {"candidate.js": body}, filename="0.asar")
    write_coquery_archive(
        resources, {f"other-{i}.js": member_runtime_body() for i in range(3)}, filename="1.asar"
    )
    report = bundled_plugin_lifecycle(bundle)
    capture = report["runtime_symbol_key_capture"]
    assert capture["physical_candidate_entries"] == capture["logical_candidate_entries"] == 1
    assert capture["reason"] == "candidate_map_unavailable"
    assert capture["total_runtime_context_bytes_read"] == 0
    assert all(source["runtime_symbol_key_observations"] == [] for source in report["sources"])


def test_runtime_key_later_ambiguity_preserves_old_entry_prefix_and_two_stage_totals(tmp_path):
    bundle, resources = resources_for(tmp_path)
    baseline = entry_prefix_body().replace(b"var modules={fGFs(e,t,n){}};", b"")
    baseline += b" " * (60000 - len(baseline))
    selected = member_runtime_body() + b";var m={525659:1};"
    contents = coquery_contents(selected)
    contents["baseline.js"] = baseline
    write_coquery_archive(resources, contents, filename="0.asar")
    write_coquery_archive(resources, coquery_contents(selected), filename="1.asar")
    report = bundled_plugin_lifecycle(bundle)
    first, second = report["sources"]
    assert report["runtime_symbol_key_capture"]["reason"] == "global_entry_ambiguity"
    assert report["runtime_symbol_key_capture"]["total_runtime_context_bytes_read"] == len(selected)
    assert (
        first["runtime_symbol_key_observations"] == second["runtime_symbol_key_observations"] == []
    )
    assert second["runtime_symbol_key_capture"]["context_bytes_read"] == 0
    assert len(first["entry_prefix_observations"]) == 1
    assert first["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert report["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    assert len(first["references"]) == 14


@pytest.mark.parametrize("state", ["missing", "empty", "standalone", "invalid-index", "overlap"])
def test_runtime_key_unknown_or_refused_indexes_never_report_scoped_zero(tmp_path, state):
    bundle, resources = resources_for(tmp_path)
    body = member_runtime_body() + b";var m={525659:1};"
    if state == "standalone":
        (resources / "public.js").write_bytes(body)
    elif state == "empty":
        (resources / "app.asar").write_bytes(b"")
    elif state in ("invalid-index", "overlap"):
        files = {"public.js": {"offset": "0", "size": len(body)}}
        if state == "invalid-index":
            files["../bad.js"] = files.pop("public.js")
        else:
            files["overlap.js"] = {"offset": "1", "size": len(body) - 1}
        (resources / "app.asar").write_bytes(canonical_asar({"files": files}, body))
    report = bundled_plugin_lifecycle(bundle)
    assert report["runtime_symbol_key_capture"]["scan_performed"] is False
    assert report["runtime_symbol_key_capture"]["key_occurrence_count"] is None
    assert report["runtime_symbol_key_capture"]["coverage_complete"] is False
    assert report["runtime_symbol_key_capture"]["total_runtime_context_bytes_read"] == 0
    assert all(source["runtime_symbol_key_observations"] == [] for source in report["sources"])


def test_runtime_key_reuses_one_open_map_parse_and_excludes_nonmember_and_private_payloads(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body(hmr=True) + b";var m={525659:1};"
    contents = coquery_contents(selected)
    contents["private.bin"] = b"PRIVATE_NONJS_KEY x.__rspack_esm_ids;var m={525659:1};"
    contents["hoisted.js"] = b"PRIVATE_NONMEMBER_KEY;var m={525659:1};"
    files, payload = {}, b""
    for name, body in contents.items():
        files[name] = {"offset": str(len(payload)), "size": len(body)}
        payload += body
    files["shared.bin"] = dict(files["candidate.js"])
    files["unpacked.js"] = {"size": 1, "unpacked": True}
    files["link.js"] = {"link": "unpacked.js"}
    raw = canonical_asar({"files": files}, payload)
    path = resources / "app.asar"
    path.write_bytes(raw)
    original_open, original_map, original_json = Path.open, codex_handoff.mmap.mmap, json.loads
    opened, mapped, parsed = [], [], []

    def observe_open(target, *args, **kwargs):
        assert target == path
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    def observe_json(*args, **kwargs):
        parsed.append(1)
        return original_json(*args, **kwargs)

    # Forward actual OS/stdlib boundaries; preserve real data, observer and parser.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        boundary.setattr(codex_handoff.json, "loads", observe_json)
        report = bundled_plugin_lifecycle(bundle)
    assert opened == [path]
    assert mapped == [len(raw)]
    assert parsed == [1]
    [source] = report["sources"]
    capture = source["runtime_symbol_key_capture"]
    assert capture["ranges_searched"] == 4
    assert capture["bytes_searched"] == sum(
        len(body) for name, body in contents.items() if name not in ("private.bin", "hoisted.js")
    )
    assert capture["key_occurrence_count"] == 1
    assert capture["logical_candidate_entries"] == 1
    [observation] = source["runtime_symbol_key_observations"]
    assert observation["context"] == selected.decode()
    assert "PRIVATE_NONJS_KEY" not in json.dumps(report)
    assert "PRIVATE_NONMEMBER_KEY" not in json.dumps(report)


def test_runtime_key_source_cap_never_opens_seventeenth_member_key_source(tmp_path, monkeypatch):
    bundle, resources = resources_for(tmp_path)
    for index in range(16):
        write_prefix_archive(
            resources, b"export const __rspack_esm_ids=[1];", name=f"{index:02}.asar"
        )
    forbidden = resources / "16.asar"
    write_coquery_archive(
        resources,
        coquery_contents(member_runtime_body() + b";var m={525659:1};"),
        filename=forbidden.name,
    )
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != forbidden
        return original_open(target, *args, **kwargs)

    # Observe the real source-count boundary without replacing source discovery.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle)
    assert report["source_limit_reached"] is True
    capture = report["runtime_symbol_key_capture"]
    assert capture["key_occurrence_count"] == 0
    assert capture["ranges_searched"] == capture["bytes_searched"] == 0
    assert capture["coverage_complete"] is False
    assert capture["total_runtime_context_bytes_read"] == 0


def test_runtime_key_discovery_refusal_keeps_unobserved_scope_unknown(tmp_path):
    bundle, resources = resources_for(tmp_path)
    for index in range(20001):
        (resources / f"asset-{index:05}.txt").touch()
    report = bundled_plugin_lifecycle(bundle)
    assert report["discovery_truncated"] is True
    assert report["sources"] == []
    assert report["runtime_symbol_key_capture"]["key_occurrence_count"] is None
    assert report["runtime_symbol_key_capture"]["scan_performed"] is False
    assert report["runtime_symbol_key_capture"]["coverage_complete"] is False


def test_runtime_key_extra_matching_pass_is_bounded_by_actual_shared_map_prefix(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    first_body = member_runtime_body()
    large_start = len(first_body)
    header = {
        "files": {
            "first.js": {"offset": "0", "size": len(first_body)},
            "large.js": {"offset": str(large_start), "size": BYTE_LIMIT + 256},
        }
    }
    framed = canonical_asar(header)
    first = resources / "app.asar"
    with first.open("wb") as stream:
        stream.write(framed + first_body + member_runtime_body())
        stream.seek(BYTE_LIMIT + 1)
        stream.write(b"PRIVATE_KEY_AFTER_MAP;var m={525659:1};")
        stream.truncate(len(framed) + large_start + BYTE_LIMIT + 256)
    later = resources / "later.asar"
    write_coquery_archive(
        resources,
        coquery_contents(member_runtime_body() + b";var m={525659:1};"),
        filename=later.name,
    )
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != later
        return original_open(target, *args, **kwargs)

    # Sparse real ranges exercise the unchanged shared256MiB cap plus the new scoped pass.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle)
    first_source, later_source = report["sources"]
    assert first_source["runtime_symbol_member_capture"]["physical_candidate_entries"] == 2
    assert first_source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    capture = first_source["runtime_symbol_key_capture"]
    assert capture["ranges_searched"] == 2
    assert capture["bytes_searched"] == BYTE_LIMIT - len(framed)
    assert capture["key_occurrence_count"] == 0
    assert capture["coverage_complete"] is False
    assert later_source["read_status"] == "byte_budget"
    assert later_source["runtime_symbol_key_capture"]["key_occurrence_count"] is None
    assert report["runtime_symbol_key_capture"]["total_runtime_context_bytes_read"] == 0
    assert "PRIVATE_KEY_AFTER_MAP" not in json.dumps(report)


def test_runtime_focus_member_mode_reads_one_alternative_window_before_any_key_window(tmp_path):
    bundle, resources = resources_for(tmp_path)
    selected = (
        b" " * 20000
        + member_runtime_body(hmr=True)
        + b" " * 100000
        + b";var m={525659:1};"
        + b" " * 40000
    )
    write_coquery_archive(resources, coquery_contents(selected))
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")
    assert report["runtime_context_selection"] == {
        "policy": "member-v1",
        "key_context": "not_requested",
        "runtime_read_limit_bytes": 32768,
    }
    assert "runtime_symbol_key_capture" not in report
    [source] = report["sources"]
    assert "runtime_symbol_key_capture" not in source
    assert "runtime_symbol_key_observations" not in source
    capture = source["runtime_symbol_key_member_capture"]
    assert capture["context_focus"] == "member-v1"
    assert capture["captured_count"] == 1
    assert capture["context_bytes_read"] == capture["total_runtime_context_bytes_read"] == 32768
    assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    [observation] = source["runtime_symbol_key_member_observations"]
    assert observation["reference_kind"] == "public_key_selected_member_context"
    assert observation["member_span_in_context"] is True
    assert observation["key_span_in_context"] is False
    assert observation["member_occurrence_count"] == 2
    assert observation["context"].count(".__rspack_esm_ids") == 2
    assert "525659" not in observation["context"]
    assert observation["context_bytes"] == 32768
    assert observation["status"] == "unresolved"
    for field in (
        "lexical_context_verified",
        "runtime_binding_established",
        "mapping_resolved",
        "definitions_resolved",
    ):
        assert observation[field] is False


def test_runtime_focus_explicit_key_default_preserves_entire_legacy_report(tmp_path):
    bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body() + b" " * 40000 + b";var m={525659:1};"
    write_coquery_archive(resources, coquery_contents(selected))
    implicit = bundled_plugin_lifecycle(bundle)
    explicit = bundled_plugin_lifecycle(bundle, runtime_context_policy="key-v1")
    assert implicit == explicit
    assert "runtime_context_selection" not in implicit
    assert "runtime_symbol_key_member_capture" not in implicit
    assert "context_focus" not in implicit["runtime_symbol_key_capture"]
    assert len(implicit["sources"][0]["runtime_symbol_key_observations"]) == 1
    assert "runtime_symbol_key_member_observations" not in implicit["sources"][0]


@pytest.mark.parametrize("policy", ["MEMBER-v1", "UNTRUSTED_POLICY_VALUE", "member-v2"])
def test_runtime_focus_invalid_policy_is_rejected_before_any_io_without_echo(
    tmp_path, monkeypatch, policy
):
    bundle, _resources = resources_for(tmp_path)
    touched = []

    def forbidden_stat(*args, **kwargs):
        touched.append(1)
        raise AssertionError("Policy validation must precede filesystem access")

    # Observe the filesystem boundary; policy validation remains the real public helper.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "stat", forbidden_stat)
        with pytest.raises(ValueError) as failure:
            bundled_plugin_lifecycle(bundle, runtime_context_policy=policy)
    assert policy not in str(failure.value)
    assert touched == []


@pytest.mark.parametrize("length", [36, 32767, 32768, 32769])
def test_runtime_focus_full_member_span_is_bounded_without_selecting_subset(tmp_path, length):
    bundle, resources = resources_for(tmp_path)
    selected = b" " * 20000 + b"x.__rspack_esm_ids;" + b" " * (length - 36)
    selected += b"y.__rspack_esm_ids;var m={525659:1};" + b" " * 40000
    starts = write_coquery_archive(resources, coquery_contents(selected))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")["sources"]
    capture = source["runtime_symbol_key_member_capture"]
    a = starts["candidate.js"] + selected.index(b".__rspack_esm_ids")
    z = starts["candidate.js"] + selected.rindex(b".__rspack_esm_ids") + 17
    assert z - a == length
    assert capture["member_span_start"] == a
    assert capture["member_span_end"] == z
    assert capture["member_occurrence_count"] == 2
    if length > 32768:
        assert capture["reason"] == "member_span_limit"
        assert capture["context_bytes_read"] == 0
        assert source["runtime_symbol_key_member_observations"] == []
    else:
        [observation] = source["runtime_symbol_key_member_observations"]
        remaining = 32768 - length
        assert observation["context_start"] == a - remaining // 2
        assert observation["context_bytes"] == 32768
        assert observation["member_span_in_context"] is True
        assert observation["context"].count(".__rspack_esm_ids") == 2


def test_runtime_focus_member_policy_retains_original_key_span_eligibility_guard(tmp_path):
    bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body() + b';var m={525659:"' + b"a" * 40000 + b'",525659:2};'
    write_coquery_archive(resources, coquery_contents(selected))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")["sources"]
    assert source["runtime_symbol_key_member_capture"]["reason"] == "key_span_limit"
    assert source["runtime_symbol_key_member_capture"]["context_bytes_read"] == 0
    assert source["runtime_symbol_key_member_observations"] == []


@pytest.mark.parametrize("hmr", [False, True])
def test_runtime_focus_small_entry_can_contain_both_numeric_spans_without_binding(tmp_path, hmr):
    bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body(hmr=hmr) + b";var m={525659:1};"
    write_coquery_archive(resources, coquery_contents(selected))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")["sources"]
    [observation] = source["runtime_symbol_key_member_observations"]
    assert observation["key_span_in_context"] is True
    assert observation["member_span_in_context"] is True
    assert observation["member_occurrence_count"] == 1 + int(hmr)
    assert observation["context"] == selected.decode()
    assert observation["runtime_binding_established"] is False
    assert observation["mapping_resolved"] is False


def test_runtime_focus_entry_end_clipping_never_rebalances_to_consume_more_bytes(tmp_path):
    bundle, resources = resources_for(tmp_path)
    selected = b"var m={525659:1};" + b" " * 60000 + member_runtime_body(hmr=True)
    starts = write_coquery_archive(resources, coquery_contents(selected))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")["sources"]
    [observation] = source["runtime_symbol_key_member_observations"]
    member_start = starts["candidate.js"] + selected.index(b".__rspack_esm_ids")
    span = selected.rindex(b".__rspack_esm_ids") + 17 - selected.index(b".__rspack_esm_ids")
    before = (32768 - span) // 2
    assert observation["context_start"] == member_start - before
    assert observation["context_start"] + observation["context_bytes"] == starts[
        "candidate.js"
    ] + len(selected)
    assert observation["context_bytes"] < 32768
    assert observation["key_span_in_context"] is False
    assert (
        source["runtime_symbol_key_member_capture"]["total_runtime_context_bytes_read"]
        == observation["context_bytes"]
    )
    assert len(source["runtime_symbol_key_member_observations"]) == 1
    assert "runtime_symbol_key_observations" not in source


@pytest.mark.parametrize("damage", ["inside", "start", "end"])
def test_runtime_focus_member_utf8_failure_never_falls_back_to_valid_key_window(tmp_path, damage):
    bundle, resources = resources_for(tmp_path)
    selected = bytearray(b"var m={525659:1};" + b" " * 40000 + member_runtime_body() + b" " * 40000)
    member_start = selected.index(b".__rspack_esm_ids")
    window_start = member_start - (32768 - 17) // 2
    if damage == "inside":
        selected[member_start - 100] = 255
    elif damage == "start":
        selected[window_start - 1 : window_start + 1] = "π".encode()
    else:
        selected[window_start + 32767 : window_start + 32769] = "π".encode()
    write_coquery_archive(resources, coquery_contents(bytes(selected)))
    member_report = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")
    [source] = member_report["sources"]
    assert source["runtime_symbol_key_member_capture"]["reason"] == "context_utf8_unavailable"
    assert source["runtime_symbol_key_member_capture"]["context_bytes_read"] == 32768
    assert source["runtime_symbol_key_member_observations"] == []
    assert "runtime_symbol_key_observations" not in source
    assert (
        len(bundled_plugin_lifecycle(bundle)["sources"][0]["runtime_symbol_key_observations"]) == 1
    )


@pytest.mark.parametrize("stage", ["broad", "member"])
@pytest.mark.parametrize("invalid_utf8", [False, True])
def test_runtime_focus_either_prior_runtime_read_blocks_member_policy(
    tmp_path, stage, invalid_utf8
):
    bundle, resources = resources_for(tmp_path)
    prior = (b"__rspack_esm_ids;" if stage == "broad" else member_runtime_body()) + (
        b"\xff" if invalid_utf8 else b""
    )
    write_prefix_archive(resources, prior, name="0.asar")
    write_coquery_archive(
        resources,
        coquery_contents(member_runtime_body() + b";var m={525659:1};"),
        filename="1.asar",
    )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")
    capture = report["runtime_symbol_key_member_capture"]
    assert capture["context_bytes_read"] == 0
    assert capture["total_runtime_context_bytes_read"] == len(prior)
    assert (
        report["sources"][1]["runtime_symbol_key_member_capture"]["reason"]
        == "runtime_window_already_read"
    )
    assert all(
        source["runtime_symbol_key_member_observations"] == [] for source in report["sources"]
    )


@pytest.mark.parametrize("aliases", [2, 3])
def test_runtime_focus_member_policy_never_selects_an_alias_identity(tmp_path, aliases):
    bundle, resources = resources_for(tmp_path)
    contents = coquery_contents(member_runtime_body(hmr=True) + b";var m={525659:1};")
    write_coquery_archive(
        resources, contents, aliases={f"alias-{i}.js": "candidate.js" for i in range(1, aliases)}
    )
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")["sources"]
    capture = source["runtime_symbol_key_member_capture"]
    assert capture["physical_candidate_entries"] == 1
    assert capture["logical_candidate_entries"] == aliases
    assert capture["bytes_searched"] == sum(map(len, contents.values()))
    assert capture["reason"] == "ambiguous_entry_range"
    assert capture["member_span_start"] is None
    assert capture["context_bytes_read"] == 0
    assert source["runtime_symbol_key_member_observations"] == []


@pytest.mark.parametrize("sources", [2, 3])
def test_runtime_focus_later_global_ambiguity_discards_only_member_policy_provisional(
    tmp_path, sources
):
    bundle, resources = resources_for(tmp_path)
    selected = b" " * 20000 + member_runtime_body(hmr=True) + b" " * 40000 + b";var m={525659:1};"
    for index in range(sources):
        write_coquery_archive(resources, coquery_contents(selected), filename=f"{index}.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")
    capture = report["runtime_symbol_key_member_capture"]
    assert capture["physical_candidate_entries"] == sources
    assert capture["reason"] == "global_entry_ambiguity"
    assert capture["captured_count"] == 0
    assert capture["context_bytes_read"] == capture["total_runtime_context_bytes_read"] == 32768
    for index, source in enumerate(report["sources"]):
        assert source["runtime_symbol_key_member_observations"] == []
        assert source["runtime_symbol_key_member_capture"]["context_bytes_read"] == (
            32768 if index == 0 else 0
        )
        assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
        assert "runtime_symbol_key_observations" not in source


@pytest.mark.parametrize("priority", ["rpc", "modules", "loader", "entry-prefix"])
def test_runtime_focus_member_policy_cannot_displace_any_prior_observation(tmp_path, priority):
    bundle, resources = resources_for(tmp_path)
    base = (
        entry_prefix_body(rpc_count=16)
        if priority == "rpc"
        else public_loader_body(b"{}") + b"var m={P27Z(e,t,n){}};"
        if priority == "modules"
        else public_loader_body()
        if priority == "loader"
        else entry_prefix_body()
    )
    selected = base + member_runtime_body() + b";var map={525659:1};"
    if priority == "loader":
        selected = base + member_runtime_body()
        selected += b" " * (60000 - len(selected))
    contents = coquery_contents(selected)
    if priority == "entry-prefix":
        contents = coquery_contents(member_runtime_body() + b";var map={525659:1};")
        contents["baseline.js"] = base + b" " * (60000 - len(base))
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")["sources"]
    assert (
        sum(
            len(source[key])
            for key in (
                "references",
                "module_observations",
                "loader_observations",
                "entry_prefix_observations",
                "runtime_symbol_observations",
                "runtime_symbol_member_observations",
            )
        )
        == 16
    )
    assert source["runtime_symbol_key_member_capture"]["reason"] == "observation_budget"
    assert source["runtime_symbol_key_member_capture"]["budget_omitted"] is True
    assert source["runtime_symbol_key_member_observations"] == []
    assert source["runtime_symbol_key_member_capture"]["context_bytes_read"] == 0
    if priority == "entry-prefix":
        assert len(source["entry_prefix_observations"]) == 1


def test_runtime_focus_partial_map_contains_all_selected_members_and_keeps_key_numeric(tmp_path):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    _bundle, resources = resources_for(tmp_path)
    selected = b"var m={525659:1};" + b" " * 20000 + member_runtime_body(hmr=True) + b" " * 40000
    contents = {f"other-{i}.js": member_runtime_body() for i in range(3)}
    contents["candidate.js"] = selected
    starts = write_coquery_archive(resources, contents)
    mapped_selected = selected.rindex(b".__rspack_esm_ids") + 17 + 100
    source = _plugin_source_references(
        resources,
        resources / "app.asar",
        starts["candidate.js"] + mapped_selected,
        runtime_context_policy="member-v1",
    )
    capture = source["runtime_symbol_key_member_capture"]
    assert capture["coverage_complete"] is False
    assert capture["member_occurrence_count"] == 2
    [observation] = source["runtime_symbol_key_member_observations"]
    assert observation["member_span_in_context"] is True
    assert observation["key_span_in_context"] is False
    assert (
        observation["context_start"] + observation["context_bytes"]
        == starts["candidate.js"] + mapped_selected
    )
    assert observation["context_truncated"] is True


def test_runtime_focus_member_policy_preserves_unavailable_earlier_map_refusal(tmp_path):
    bundle, resources = resources_for(tmp_path)
    selected = entry_prefix_body(rpc_count=16) + member_runtime_body() + b";var map={525659:1};"
    write_coquery_archive(resources, {"candidate.js": selected}, filename="0.asar")
    write_coquery_archive(
        resources, {f"other-{i}.js": member_runtime_body() for i in range(3)}, filename="1.asar"
    )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")
    assert report["runtime_symbol_key_member_capture"]["reason"] == "candidate_map_unavailable"
    assert report["runtime_symbol_key_member_capture"]["total_runtime_context_bytes_read"] == 0
    assert all(
        source["runtime_symbol_key_member_observations"] == [] for source in report["sources"]
    )


def test_runtime_focus_member_policy_keeps_entry_prefix_allowance_separate(tmp_path):
    bundle, resources = resources_for(tmp_path)
    baseline = entry_prefix_body().replace(b"var modules={fGFs(e,t,n){}};", b"")
    baseline += b" " * (60000 - len(baseline))
    selected = b" " * 20000 + member_runtime_body(hmr=True) + b" " * 40000 + b";var map={525659:1};"
    contents = coquery_contents(selected)
    contents["baseline.js"] = baseline
    write_coquery_archive(resources, contents)
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")
    [source] = report["sources"]
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert source["runtime_symbol_key_member_capture"]["total_runtime_context_bytes_read"] == 32768
    assert (
        len(source["references"])
        + len(source["entry_prefix_observations"])
        + len(source["runtime_symbol_key_member_observations"])
        == 16
    )
    assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0


@pytest.mark.parametrize("state", ["missing", "empty", "standalone", "invalid-index", "overlap"])
def test_runtime_focus_member_mode_labels_unknown_or_refused_scopes_without_legacy_fields(
    tmp_path, state
):
    bundle, resources = resources_for(tmp_path)
    body = member_runtime_body() + b";var m={525659:1};"
    if state == "standalone":
        (resources / "public.js").write_bytes(body)
    elif state == "empty":
        (resources / "app.asar").write_bytes(b"")
    elif state in ("invalid-index", "overlap"):
        files = {"public.js": {"offset": "0", "size": len(body)}}
        if state == "invalid-index":
            files["../bad.js"] = files.pop("public.js")
        else:
            files["overlap.js"] = {"offset": "1", "size": len(body) - 1}
        (resources / "app.asar").write_bytes(canonical_asar({"files": files}, body))
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")
    assert report["runtime_context_selection"]["key_context"] == "not_requested"
    assert "runtime_symbol_key_capture" not in report
    assert report["runtime_symbol_key_member_capture"]["key_occurrence_count"] is None
    assert report["runtime_symbol_key_member_capture"]["context_bytes_read"] == 0
    for source in report["sources"]:
        assert "runtime_symbol_key_observations" not in source
        assert source["runtime_symbol_key_member_observations"] == []


def test_runtime_focus_member_mode_reuses_one_open_map_parse_and_never_reads_private_payloads(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    selected = b" " * 20000 + member_runtime_body(hmr=True) + b" " * 40000 + b";var map={525659:1};"
    contents = coquery_contents(selected)
    contents["excluded.bin"] = b"PRIVATE_EXCLUDED_FOCUS x.__rspack_esm_ids;var map={525659:1};"
    files, payload = {}, b""
    for name, body in contents.items():
        files[name] = {"offset": str(len(payload)), "size": len(body)}
        payload += body
    files["nonjs-alias.bin"] = dict(files["candidate.js"])
    files["unpacked.js"] = {"size": 1, "unpacked": True}
    files["linked.js"] = {"link": "unpacked.js"}
    raw = canonical_asar({"files": files}, payload)
    path = resources / "app.asar"
    path.write_bytes(raw)
    original_open, original_map, original_json = Path.open, codex_handoff.mmap.mmap, json.loads
    opened, mapped, parsed = [], [], []

    def observe_open(target, *args, **kwargs):
        assert target == path
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    def observe_json(*args, **kwargs):
        parsed.append(1)
        return original_json(*args, **kwargs)

    # Forward real resource/stdlib boundaries; no observer, matcher or data replacement.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        boundary.setattr(codex_handoff.json, "loads", observe_json)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")
    assert opened == [path]
    assert mapped == [len(raw)]
    assert parsed == [1]
    [source] = report["sources"]
    capture = source["runtime_symbol_key_member_capture"]
    assert capture["bytes_searched"] == sum(
        len(body) for name, body in contents.items() if name != "excluded.bin"
    )
    assert capture["total_runtime_context_bytes_read"] == 32768
    [observation] = source["runtime_symbol_key_member_observations"]
    assert observation["member_span_in_context"] is True
    assert observation["key_span_in_context"] is False
    assert "PRIVATE_EXCLUDED_FOCUS" not in json.dumps(report)


def test_runtime_focus_both_native_callers_explicitly_select_one_getter_read_report():
    import ast

    root = Path(__file__).parent / "integration"
    for filename in ("test_ug_codex_desktop_windows.py", "test_ug_codex_desktop_macos.py"):
        tree = ast.parse((root / filename).read_bytes())
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "bundled_plugin_lifecycle"
        ]
        assert len(calls) == 1
        policies = [arg.value for arg in calls[0].keywords if arg.arg == "runtime_context_policy"]
        assert len(policies) == 1
        assert isinstance(policies[0], ast.Constant)
        assert policies[0].value == "read-v1"


def test_runtime_focus_member_mode_keeps_source_cap_and_never_opens_seventeenth_source(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    for index in range(16):
        write_prefix_archive(
            resources, b"export const __rspack_esm_ids=[1];", name=f"{index:02}.asar"
        )
    forbidden = resources / "16.asar"
    write_coquery_archive(
        resources,
        coquery_contents(member_runtime_body() + b";var m={525659:1};"),
        filename=forbidden.name,
    )
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != forbidden
        return original_open(target, *args, **kwargs)

    # Observe actual opens; do not replace source discovery or mode selection.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")
    assert report["source_limit_reached"] is True
    assert len(report["sources"]) == 16
    assert report["runtime_symbol_key_member_capture"]["coverage_complete"] is False
    assert report["runtime_symbol_key_member_capture"]["context_bytes_read"] == 0
    assert "runtime_symbol_key_capture" not in report


def test_runtime_focus_member_mode_keeps_discovery_refusal_unknown(tmp_path):
    bundle, resources = resources_for(tmp_path)
    for index in range(20001):
        (resources / f"asset-{index:05}.txt").touch()
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")
    assert report["discovery_truncated"] is True
    assert report["sources"] == []
    assert report["runtime_symbol_key_member_capture"]["key_occurrence_count"] is None
    assert report["runtime_symbol_key_member_capture"]["coverage_complete"] is False
    assert report["runtime_symbol_key_member_capture"]["context_bytes_read"] == 0
    assert report["runtime_context_selection"]["key_context"] == "not_requested"


def test_runtime_focus_member_mode_uses_actual_shared_map_cap_without_fallback(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    first_body = member_runtime_body()
    header = {
        "files": {
            "first.js": {"offset": "0", "size": len(first_body)},
            "large.js": {"offset": str(len(first_body)), "size": BYTE_LIMIT + 256},
        }
    }
    framed = canonical_asar(header)
    first = resources / "app.asar"
    with first.open("wb") as stream:
        stream.write(framed + first_body + member_runtime_body())
        stream.seek(BYTE_LIMIT + 1)
        stream.write(b"PRIVATE_AFTER_FOCUS_MAP;var m={525659:1};")
        stream.truncate(len(framed) + len(first_body) + BYTE_LIMIT + 256)
    later = resources / "later.asar"
    write_coquery_archive(
        resources,
        coquery_contents(member_runtime_body() + b";var m={525659:1};"),
        filename=later.name,
    )
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != later
        return original_open(target, *args, **kwargs)

    # Exercise the unchanged256MiB shared mapping on real sparse data.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="member-v1")
    source, unread = report["sources"]
    assert source["bytes_scanned"] == BYTE_LIMIT
    assert source["runtime_symbol_key_member_capture"]["bytes_searched"] == BYTE_LIMIT - len(framed)
    assert source["runtime_symbol_key_member_capture"]["key_occurrence_count"] == 0
    assert source["runtime_symbol_key_member_capture"]["coverage_complete"] is False
    assert unread["read_status"] == "byte_budget"
    assert unread["runtime_symbol_key_member_capture"]["key_occurrence_count"] is None
    assert report["runtime_symbol_key_member_capture"]["total_runtime_context_bytes_read"] == 0
    assert "PRIVATE_AFTER_FOCUS_MAP" not in json.dumps(report)


def test_runtime_getter_focus_reads_one_assignment_head_alternative(tmp_path):
    bundle, resources = resources_for(tmp_path)
    selected = (
        b" " * 20000
        + b"p.u=e=>lookup(e);"
        + b" " * 40000
        + b"var map={525659:1};"
        + b" " * 40000
        + member_runtime_body(hmr=True)
        + b";import('../'+p.u(e));"
        + b" " * 40000
    )
    starts = write_coquery_archive(resources, coquery_contents(selected))
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")
    assert report["runtime_context_selection"] == {
        "policy": "getter-v1",
        "key_context": "not_requested",
        "member_context": "not_requested",
        "runtime_read_limit_bytes": 32768,
    }
    [source] = report["sources"]
    capture = source["runtime_symbol_key_getter_capture"]
    assert capture["context_focus"] == "getter-v1"
    assert capture["probe_performed"] is capture["probe_scan_complete"] is True
    assert capture["probe_bytes_searched"] == len(selected)
    assert capture["raw_token_match_count"] == capture["token_count"] == 2
    assert capture["rejected_boundary_count"] == 0
    assert capture["simple_assignment_count"] == capture["invocation_count"] == 1
    assert capture["classification_byte_checks"] <= 68 * capture["raw_token_match_count"]
    assert capture["context_bytes_read"] == capture["total_runtime_context_bytes_read"] == 32768
    assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    [observation] = source["runtime_symbol_key_getter_observations"]
    a = starts["candidate.js"] + selected.index(b"p.u=")
    assert observation["getter_candidate_span_start"] == a
    assert observation["getter_candidate_span_end"] == a + 4
    assert observation["getter_candidate_in_context"] is True
    assert observation["key_span_in_context"] is observation["member_span_in_context"] is False
    assert observation["reference_kind"] == "public_p_u_assignment_candidate"
    assert observation["context"].encode() == selected[3618:36386]
    assert observation["status"] == "unresolved"
    for field in (
        "lexical_context_verified",
        "runtime_binding_established",
        "mapping_resolved",
        "definitions_resolved",
    ):
        assert observation[field] is False
    for field in ("runtime_symbol_key_capture", "runtime_symbol_key_member_capture"):
        assert field not in source and field not in report


def getter_contents(query, *, padding=0):
    selected = (
        member_runtime_body(hmr=True) + b";var map={525659:1};" + b" " * padding + b";" + query
    )
    return coquery_contents(selected)


@pytest.mark.parametrize(
    "query,raw,rejected,assignment,invocation,other,spacing",
    [
        (b"p.u=e=>e;", 1, 0, 1, 0, 0, 0),
        (b"p.u \t\r\n =function(e){};", 1, 0, 1, 0, 0, 0),
        (b"p.u(e);", 1, 0, 0, 1, 0, 0),
        (b"p.u (e);", 1, 0, 0, 1, 0, 0),
        (b"p.u==x;p.u===x;p.u=>x;", 3, 0, 0, 0, 3, 0),
        (b"p.u+=x;p.u||=x;p.u??=x;", 3, 0, 0, 0, 3, 0),
        (b"p.u.x;", 1, 0, 0, 0, 1, 0),
        (b"p.u/**/=x;", 1, 0, 0, 0, 1, 0),
        (b"ap.u=0;p.uX=0;xp.u=0;p.u_=0;p.u$=0;p.u0=0;x.p.u=0;", 7, 7, 0, 0, 0, 0),
        (b"p['u']=x;p[\"u\"]=x;p .u=x;p. u=x;p?.u=x;", 0, 0, 0, 0, 0, 0),
        (b"q.u=x;Object.defineProperty(p,'u',{});", 0, 0, 0, 0, 0, 0),
        (b"p.\\u0075=x;", 0, 0, 0, 0, 0, 0),
        (b"/* p.u=x */", 1, 0, 1, 0, 0, 0),
        (b"'p.u=x'", 1, 0, 1, 0, 0, 0),
        (b"function f(p){p.u=x;}", 1, 0, 1, 0, 0, 0),
        ("πp.u=x;".encode(), 1, 0, 1, 0, 0, 0),
        (b"p.u" + b" " * 64 + b"=x;", 1, 0, 1, 0, 0, 0),
        (b"p.u" + b" " * 65 + b"=x;", 1, 0, 0, 0, 0, 1),
        (b"p.u", 1, 0, 0, 0, 1, 0),
        (b"p.u=", 1, 0, 1, 0, 0, 0),
        (b"p.u" + b" " * 64, 1, 0, 0, 0, 1, 0),
        (b"p.u=x;p.u=y;", 2, 0, 2, 0, 0, 0),
        (b"p.u=x;p.u" + b" " * 65 + b"=y;", 2, 0, 1, 0, 0, 1),
    ],
)
def test_runtime_getter_lexical_classes_and_raw_work_are_honest(
    tmp_path, query, raw, rejected, assignment, invocation, other, spacing
):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, getter_contents(query))
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_capture"]
    assert cap["probe_scan_complete"] is True
    assert cap["raw_token_match_count"] == raw
    assert cap["rejected_boundary_count"] == rejected
    assert cap["token_count"] == raw - rejected
    assert cap["simple_assignment_count"] == assignment
    assert cap["invocation_count"] == invocation
    assert cap["other_shape_count"] == other
    assert cap["spacing_limit_count"] == spacing
    assert cap["boundary_unclassified_count"] == 0
    assert cap["token_count"] == sum(
        cap[key]
        for key in (
            "simple_assignment_count",
            "invocation_count",
            "other_shape_count",
            "boundary_unclassified_count",
            "spacing_limit_count",
        )
    )
    assert cap["classification_byte_checks"] <= 68 * raw
    if raw:
        assert cap["classification_byte_checks"] > 0
    assert cap["captured_count"] == int(assignment == 1 and not spacing)
    if assignment != 1 or spacing:
        assert cap["getter_candidate_span_start"] is cap["getter_candidate_span_end"] is None
        assert cap["context_bytes_read"] == 0
    for obs in source["runtime_symbol_key_getter_observations"]:
        assert obs["lexical_context_verified"] is obs["definitions_resolved"] is False
        assert obs["runtime_binding_established"] is obs["mapping_resolved"] is False
    root = report["runtime_symbol_key_getter_capture"]
    for key in (
        "raw_token_match_count",
        "rejected_boundary_count",
        "token_count",
        "classification_byte_checks",
        "getter_candidate_span_start",
    ):
        assert root[key] == cap[key]


@pytest.mark.parametrize("suffix,expected_checks", [(b"xp.u=1;", 1), (b"p.ux=1;", 2)])
def test_runtime_getter_near_names_have_zero_accepted_tokens_but_nonzero_work(
    tmp_path, suffix, expected_checks
):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, getter_contents(suffix))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")["sources"]
    cap = source["runtime_symbol_key_getter_capture"]
    assert cap["raw_token_match_count"] == cap["rejected_boundary_count"] == 1
    assert cap["token_count"] == 0
    assert cap["classification_byte_checks"] == expected_checks
    assert cap["context_bytes_read"] == 0
    assert cap["reason"] == "p_u_token_absent_in_selected_entry"


@pytest.mark.parametrize("cut", [b"p.u", b"p.u=", b"p.u ", b"p.u=x;"])
def test_runtime_getter_partial_entry_or_operator_boundary_never_captures(tmp_path, cut):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    _bundle, resources = resources_for(tmp_path)
    query = b";" + cut
    selected = member_runtime_body() + b";var map={525659:1};" + query + b"PRIVATE_UNMAPPED_GETTER"
    contents = {f"other-{i}.js": member_runtime_body() for i in range(3)}
    contents["candidate.js"] = selected
    starts = write_coquery_archive(resources, contents)
    mapped = len(selected) - len(b"PRIVATE_UNMAPPED_GETTER")
    source = _plugin_source_references(
        resources,
        resources / "app.asar",
        starts["candidate.js"] + mapped,
        runtime_context_policy="getter-v1",
    )
    cap = source["runtime_symbol_key_getter_capture"]
    assert cap["probe_performed"] is True
    assert cap["probe_scan_complete"] is False
    assert cap["probe_bytes_searched"] == mapped
    assert cap["boundary_unclassified_count"] == int(cut != b"p.u=x;")
    assert cap["reason"] == "probe_partial_or_classification_incomplete"
    assert cap["getter_candidate_span_start"] is None
    assert cap["context_bytes_read"] == 0
    assert source["runtime_symbol_key_getter_observations"] == []
    assert "PRIVATE_UNMAPPED_GETTER" not in json.dumps(source)


@pytest.mark.parametrize("shape", ["start", "end", "utf8-start", "utf8-end", "invalid"])
def test_runtime_getter_entry_clipping_and_strict_utf8_never_shift_or_fallback(tmp_path, shape):
    bundle, resources = resources_for(tmp_path)
    base = member_runtime_body() + b";var map={525659:1};"
    if shape == "start":
        selected = b"p.u=x;" + b" " * 40000 + base
    elif shape == "end":
        selected = base + b" " * 40000 + b"p.u=x;"
    else:
        selected = b" " * 20000 + b"p.u=x;" + b" " * 40000 + base
        # A four-byte head gives window [3618,36386); each damaged edge is fixed.
        damage = 3618 if shape == "utf8-start" else 36385 if shape == "utf8-end" else 10000
        value = "π".encode() if shape != "invalid" else b"\xff"
        at = damage - 1 if shape == "utf8-start" else damage
        selected = selected[:at] + value + selected[at + len(value) :]
    write_coquery_archive(resources, coquery_contents(selected))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")["sources"]
    cap = source["runtime_symbol_key_getter_capture"]
    assert cap["probe_scan_complete"] is True
    assert cap["simple_assignment_count"] == 1
    if shape in ("start", "end"):
        [obs] = source["runtime_symbol_key_getter_observations"]
        assert obs["context_bytes"] < 32768
        assert obs["getter_candidate_in_context"] is True
        if shape == "start":
            assert obs["context_start"] == obs["entry"]["offset"]
        else:
            assert obs["context_start"] + obs["context_bytes"] == (
                obs["entry"]["offset"] + obs["entry"]["size"]
            )
    else:
        assert cap["context_bytes_read"] == cap["total_runtime_context_bytes_read"] == 32768
        assert cap["reason"] == "context_utf8_unavailable"
        assert cap["captured_count"] == 0
        assert source["runtime_symbol_key_getter_observations"] == []


@pytest.mark.parametrize("guard", ["key-span", "member-span", "broad-unique", "member-unique"])
def test_runtime_getter_keeps_old_eligibility_gates_before_probe(tmp_path, guard):
    bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body() + b";var map={525659:1};p.u=x;"
    count = 3
    if guard == "key-span":
        selected += b" " * 40000 + b"var map={525659:2};"
    elif guard == "member-span":
        selected += b" " * 40000 + member_runtime_body()
    elif guard == "broad-unique":
        count = 0
    elif guard == "member-unique":
        selected += b";__rspack_esm_ids;"
        count = 0
    write_coquery_archive(resources, coquery_contents(selected, other_count=count))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")["sources"]
    cap = source["runtime_symbol_key_getter_capture"]
    assert cap["probe_performed"] is False
    assert cap["raw_token_match_count"] is None
    assert cap["probe_bytes_searched"] == cap["classification_byte_checks"] == 0
    assert cap["context_bytes_read"] == 0
    assert cap["reason"] == (
        "key_span_limit"
        if guard == "key-span"
        else "member_span_limit"
        if guard == "member-span"
        else "runtime_window_already_read"
    )


@pytest.mark.parametrize("aliases", [2, 3])
def test_runtime_getter_logical_aliases_never_probe_or_pick_identity(tmp_path, aliases):
    bundle, resources = resources_for(tmp_path)
    contents = getter_contents(b"p.u=x;")
    write_coquery_archive(
        resources,
        contents,
        aliases={f"alias-{i}.js": "candidate.js" for i in range(aliases - 1)},
    )
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")["sources"]
    cap = source["runtime_symbol_key_getter_capture"]
    assert cap["physical_candidate_entries"] == 1
    assert cap["logical_candidate_entries"] == aliases
    assert cap["reason"] == "ambiguous_entry_range"
    assert cap["probe_performed"] is False
    assert source["runtime_symbol_key_getter_observations"] == []


@pytest.mark.parametrize("sources", [2, 3])
def test_runtime_getter_later_global_ambiguity_discards_only_new_window_and_never_reprobes(
    tmp_path, sources
):
    bundle, resources = resources_for(tmp_path)
    selected = b" " * 20000 + b"p.u=x;" + b" " * 40000 + member_runtime_body()
    selected += b";var map={525659:1};"
    for index in range(sources):
        write_coquery_archive(resources, coquery_contents(selected), filename=f"{index}.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")
    cap = report["runtime_symbol_key_getter_capture"]
    assert cap["reason"] == "global_entry_ambiguity"
    assert cap["getter_candidate_span_start"] is cap["getter_candidate_span_end"] is None
    assert cap["probe_bytes_searched"] == len(selected)
    assert cap["raw_token_match_count"] == 1
    assert cap["context_bytes_read"] == cap["total_runtime_context_bytes_read"] == 32768
    for index, source in enumerate(report["sources"]):
        sc = source["runtime_symbol_key_getter_capture"]
        assert sc["probe_performed"] is (index == 0)
        assert sc["getter_candidate_span_start"] is sc["getter_candidate_span_end"] is None
        assert sc["context_bytes_read"] == (32768 if index == 0 else 0)
        assert source["runtime_symbol_key_getter_observations"] == []
        assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0


@pytest.mark.parametrize("priority", ["rpc", "modules", "loader", "entry-prefix"])
def test_runtime_getter_last_slot_gate_precedes_any_probe_work(tmp_path, priority):
    bundle, resources = resources_for(tmp_path)
    base = (
        entry_prefix_body(rpc_count=16)
        if priority == "rpc"
        else public_loader_body(b"{}") + b"var m={P27Z(e,t,n){}};"
        if priority == "modules"
        else public_loader_body()
        if priority == "loader"
        else entry_prefix_body()
    )
    selected = base + member_runtime_body() + b";var m={525659:1};p.u=x;"
    if priority == "loader":
        selected = base + member_runtime_body() + b";p.u=x;" + b" " * 60000
    contents = coquery_contents(selected)
    if priority == "entry-prefix":
        contents = getter_contents(b"p.u=x;")
        contents["baseline.js"] = base + b" " * (60000 - len(base))
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")["sources"]
    cap = source["runtime_symbol_key_getter_capture"]
    assert cap["reason"] == "observation_budget"
    assert cap["budget_omitted"] is True
    assert cap["probe_performed"] is False
    assert cap["context_bytes_read"] == 0
    assert (
        sum(
            len(source[key])
            for key in (
                "references",
                "module_observations",
                "loader_observations",
                "entry_prefix_observations",
                "runtime_symbol_observations",
                "runtime_symbol_member_observations",
            )
        )
        == 16
    )


@pytest.mark.parametrize("stage", ["broad", "member"])
@pytest.mark.parametrize("bad_utf8", [False, True])
def test_runtime_getter_any_spent_runtime_read_blocks_probe_even_if_discarded(
    tmp_path, stage, bad_utf8
):
    bundle, resources = resources_for(tmp_path)
    prior = (b"\xff" if bad_utf8 else b"") + member_runtime_body()
    if stage == "broad":
        write_coquery_archive(resources, {"prior.js": prior}, filename="0.asar")
    else:
        write_coquery_archive(
            resources, {"prior.js": prior + b";__rspack_esm_ids;"}, filename="0.asar"
        )
    write_coquery_archive(resources, getter_contents(b"p.u=x;"), filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")
    [first, last] = report["sources"]
    cap = last["runtime_symbol_key_getter_capture"]
    assert cap["reason"] == "runtime_window_already_read"
    assert cap["probe_performed"] is False
    assert cap["context_bytes_read"] == 0
    assert report["runtime_symbol_key_getter_capture"]["total_runtime_context_bytes_read"] > 0
    assert first["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] > 0


@pytest.mark.parametrize("mode", [None, "key-v1", "member-v1"])
def test_runtime_getter_old_modes_have_no_probe_schema_and_one_original_focus(tmp_path, mode):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, getter_contents(b"p.u=x;", padding=40000))
    report = bundled_plugin_lifecycle(bundle, **({"runtime_context_policy": mode} if mode else {}))
    assert "runtime_symbol_key_getter_capture" not in report
    [source] = report["sources"]
    assert "runtime_symbol_key_getter_capture" not in source
    assert "runtime_symbol_key_getter_observations" not in source
    key = "runtime_symbol_key_member" if mode == "member-v1" else "runtime_symbol_key"
    assert len(source[key + "_observations"]) == 1
    assert "probe_performed" not in source[key + "_capture"]


@pytest.mark.parametrize("state", ["missing", "empty", "nonasar", "unpacked", "unsafe", "overlap"])
def test_runtime_getter_unvalidated_or_unrequested_states_do_not_invent_scoped_zero(
    tmp_path, state
):
    bundle, resources = resources_for(tmp_path)
    if state == "empty":
        (resources / "app.asar").write_bytes(b"")
    elif state == "nonasar":
        (resources / "app.js").write_bytes(b"p.u=PRIVATE_GETTER;")
    elif state != "missing":
        files = {"target.js": {"offset": "0", "size": 8}}
        if state == "unpacked":
            files = {"target.js": {"size": 8, "unpacked": True}}
        elif state == "unsafe":
            files = {"../target.js": {"offset": "0", "size": 8}}
        elif state == "overlap":
            files["other.js"] = {"offset": "1", "size": 7}
        (resources / "app.asar").write_bytes(canonical_asar({"files": files}, b"p.u=xxx;"))
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")
    for cap in [report["runtime_symbol_key_getter_capture"]] + [
        source["runtime_symbol_key_getter_capture"] for source in report["sources"]
    ]:
        assert cap["probe_performed"] is False
        assert cap["raw_token_match_count"] is None
        assert cap["context_bytes_read"] == 0


def test_runtime_getter_queries_only_selected_entry_reusing_one_real_open_map_parse(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    contents = getter_contents(b"p.u=x;", padding=20000)
    contents["other-0.js"] += b";p.u=UNRELATED_JS;"
    contents["excluded.bin"] = b"PRIVATE_GETTER_NONJS p.u=secret;"
    files, payload = {}, b""
    for name, body in contents.items():
        files[name] = {"offset": str(len(payload)), "size": len(body)}
        payload += body
    files["nonjs-alias.bin"] = dict(files["candidate.js"])
    files["unpacked.js"] = {"size": 1, "unpacked": True}
    files["linked.js"] = {"link": "unpacked.js"}
    path = resources / "app.asar"
    raw = canonical_asar({"files": files}, payload)
    path.write_bytes(raw)
    original_open, original_map, original_json = Path.open, codex_handoff.mmap.mmap, json.loads
    opened, mapped, parsed = [], [], []

    def observe_open(target, *args, **kwargs):
        assert target == path
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    def observe_json(*args, **kwargs):
        parsed.append(1)
        return original_json(*args, **kwargs)

    # Forward real filesystem/mapping/parser boundaries; the primary observer stays real.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        boundary.setattr(codex_handoff.json, "loads", observe_json)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")
    assert opened == [path]
    assert mapped == [len(raw)]
    assert parsed == [1]
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_capture"]
    assert cap["raw_token_match_count"] == cap["simple_assignment_count"] == 1
    assert cap["probe_bytes_searched"] == len(contents["candidate.js"])
    [obs] = source["runtime_symbol_key_getter_observations"]
    assert obs["entry"]["relative_path"] == "candidate.js"
    assert obs["getter_candidate_in_context"] is True
    assert "PRIVATE_GETTER_NONJS" not in json.dumps(report)
    assert "UNRELATED_JS" not in obs["context"]


def test_runtime_getter_earlier_unavailable_map_is_not_reopened_or_probed(tmp_path):
    bundle, resources = resources_for(tmp_path)
    selected = entry_prefix_body(rpc_count=16) + member_runtime_body()
    selected += b";var m={525659:1};p.u=x;"
    write_coquery_archive(resources, {"candidate.js": selected}, filename="0.asar")
    write_coquery_archive(
        resources, {f"other-{i}.js": member_runtime_body() for i in range(3)}, filename="1.asar"
    )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")
    first, second = report["sources"]
    assert first["runtime_symbol_key_getter_capture"]["probe_performed"] is False
    assert second["runtime_symbol_key_getter_capture"]["probe_performed"] is False
    assert report["runtime_symbol_key_getter_capture"]["context_bytes_read"] == 0
    assert report["runtime_symbol_key_getter_capture"]["reason"] == "candidate_map_unavailable"


def test_runtime_getter_entry_prefix_keeps_separate_budget_and_final_slot(tmp_path):
    bundle, resources = resources_for(tmp_path)
    selected = member_runtime_body() + b";var m={525659:1};" + b" " * 20000 + b"p.u=x;"
    selected += b" " * 40000
    contents = coquery_contents(selected)
    contents["prefix.js"] = (
        entry_prefix_body(rpc_count=14).replace(b"var modules={fGFs(e,t,n){}};", b"") + b" " * 60000
    )
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")["sources"]
    assert len(source["references"]) == 14
    assert len(source["entry_prefix_observations"]) == 1
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert source["runtime_symbol_key_getter_capture"]["context_bytes_read"] == 32768
    assert source["runtime_symbol_key_getter_capture"]["total_runtime_context_bytes_read"] == 32768
    assert len(source["runtime_symbol_key_getter_observations"]) == 1
    assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0


@pytest.mark.parametrize("policy", ["getter-v2", "GETTER-v1", "UNTRUSTED_GETTER_POLICY"])
def test_runtime_getter_invalid_policy_fails_before_filesystem_without_echo(
    tmp_path, monkeypatch, policy
):
    bundle, _resources = resources_for(tmp_path)

    def forbidden_stat(*args, **kwargs):
        raise AssertionError("Invalid policy must precede filesystem access")

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "stat", forbidden_stat)
        with pytest.raises(ValueError, match="^Unsupported runtime context policy$"):
            bundled_plugin_lifecycle(bundle, runtime_context_policy=policy)


def test_runtime_getter_same_source_multiple_cooccurrence_entries_never_probe(tmp_path):
    bundle, resources = resources_for(tmp_path)
    contents = getter_contents(b"p.u=x;")
    contents["second.js"] = member_runtime_body() + b";var m={525659:2};p.u=y;"
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")["sources"]
    cap = source["runtime_symbol_key_getter_capture"]
    assert cap["physical_candidate_entries"] == cap["logical_candidate_entries"] == 2
    assert cap["reason"] == "global_entry_ambiguity"
    assert cap["probe_performed"] is False
    assert cap["getter_candidate_span_start"] is None
    assert cap["context_bytes_read"] == 0


def test_runtime_getter_shared_map_cap_never_probes_partial_entry_or_opens_later_source(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    other = member_runtime_body()
    selected = member_runtime_body() + b";var m={525659:1};p.u=x;"
    files = {f"other-{i}.js": {"offset": str(i * len(other)), "size": len(other)} for i in range(3)}
    files["candidate.js"] = {"offset": str(3 * len(other)), "size": BYTE_LIMIT + 256}
    framed = canonical_asar({"files": files})
    first = resources / "app.asar"
    with first.open("wb") as stream:
        stream.write(framed + other * 3 + selected)
        stream.seek(BYTE_LIMIT + 1)
        stream.write(b"PRIVATE_GETTER_AFTER_MAP p.u=second;")
        stream.truncate(len(framed) + 3 * len(other) + BYTE_LIMIT + 256)
    later = resources / "later.asar"
    write_coquery_archive(resources, getter_contents(b"p.u=later;"), filename=later.name)
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != later
        return original_open(target, *args, **kwargs)

    # The real sparse archive exercises the shared256MiB mapping without cap changes.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")
    first_source, unread = report["sources"]
    cap = first_source["runtime_symbol_key_getter_capture"]
    assert first_source["bytes_scanned"] == BYTE_LIMIT
    assert cap["probe_bytes_searched"] == BYTE_LIMIT - len(framed) - 3 * len(other)
    assert cap["probe_scan_complete"] is False
    assert cap["raw_token_match_count"] == 1
    assert cap["context_bytes_read"] == 0
    assert unread["read_status"] == "byte_budget"
    assert unread["runtime_symbol_key_getter_capture"]["probe_performed"] is False
    assert report["runtime_symbol_key_getter_capture"]["total_runtime_context_bytes_read"] == 0
    assert "PRIVATE_GETTER_AFTER_MAP" not in json.dumps(report)


def test_runtime_getter_source_limit_never_opens_seventeenth_candidate_or_invents_probe_zero(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    for index in range(16):
        write_coquery_archive(
            resources,
            {"public.js": b"export const __rspack_esm_ids=[1];"},
            filename=f"{index:02}.asar",
        )
    forbidden = resources / "16.asar"
    write_coquery_archive(
        resources, getter_contents(b"p.u=PRIVATE_LATER;"), filename=forbidden.name
    )
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != forbidden
        return original_open(target, *args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")
    assert report["source_limit_reached"] is True
    assert len(report["sources"]) == 16
    cap = report["runtime_symbol_key_getter_capture"]
    assert cap["coverage_complete"] is False
    assert cap["probe_performed"] is False
    assert cap["raw_token_match_count"] is None
    assert cap["context_bytes_read"] == 0
    assert "PRIVATE_LATER" not in json.dumps(report)


def test_runtime_tail_alternative_reads_unique_other_after_complete_inventory(tmp_path):
    bundle, resources = resources_for(tmp_path)
    prefix = b'p.u=e=>"assets/async/"+e+"."+({'
    selected = (
        b" " * 20000
        + prefix
        + b"525659:'opaque'"
        + b" " * 40000
        + b'})[e]+".public";'
        + b" " * 40000
        + b'other=({1:2})[e]+".css",'
        + member_runtime_body(hmr=True)
        + b" " * 40000
    )
    starts = write_coquery_archive(resources, coquery_contents(selected))
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    assert report["runtime_context_selection"] == {
        "policy": "tail-v1",
        "key_context": "not_requested",
        "member_context": "not_requested",
        "getter_context": "not_requested",
        "runtime_read_limit_bytes": 32768,
    }
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert len(cap) == 64
    assert cap["context_focus"] == "tail-v1"
    assert cap["probe_bytes_searched"] == len(selected)
    assert cap["prefix_verified"] is cap["prefix_check_performed"] is True
    assert cap["prefix_byte_checks"] == 31
    assert cap["lookup_scan_complete"] is cap["lookup_classification_complete"] is True
    assert cap["lookup_raw_token_match_count"] == 2
    assert cap["lookup_known_css_shape_count"] == cap["lookup_other_count"] == 1
    assert cap["lookup_continuation_unclassified_count"] == 0
    assert cap["lookup_classification_byte_checks"] == 11
    assert cap["key_span_between_opener_and_lookup"] is True
    assert cap["lookup_bytes_searched"] == len(selected) - 20000 - len(prefix)
    assert cap["context_bytes_read"] == cap["total_runtime_context_bytes_read"] == 32768
    assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    [obs] = source["runtime_symbol_key_getter_tail_observations"]
    target = starts["candidate.js"] + selected.index(b'})[e]+".public"')
    assert obs["lookup_candidate_span_start"] == target
    assert obs["lookup_candidate_span_end"] == target + 5
    assert obs["lookup_candidate_in_context"] is True
    assert obs["getter_candidate_in_context"] is False
    assert obs["member_span_in_context"] is obs["key_span_in_context"] is False
    assert obs["getter_candidate_span_start"] == starts["candidate.js"] + 20000
    assert obs["prefix_span_end"] == starts["candidate.js"] + 20000 + 31
    assert obs["reference_kind"] == "public_p_u_lookup_tail_candidate"
    assert obs["context_start"] == target - 16381
    assert obs["status"] == "unresolved"
    for key in (
        "lexical_context_verified",
        "runtime_binding_established",
        "mapping_resolved",
        "definitions_resolved",
    ):
        assert obs[key] is False
    for family in ("runtime_symbol_key", "runtime_symbol_key_member", "runtime_symbol_key_getter"):
        assert family + "_capture" not in report and family + "_capture" not in source
        assert family + "_observations" not in source


def tail_contents(suffix=b"})[e];", *, before=b"", map_body=b"525659:1", after=b"", prefix=None):
    prefix = b'p.u=e=>"assets/async/"+e+"."+({' if prefix is None else prefix
    return coquery_contents(
        member_runtime_body(hmr=True) + b";" + before + prefix + map_body + suffix + after
    )


@pytest.mark.parametrize(
    "suffix,raw,css,other,unknown,checks",
    [
        (b";", 0, 0, 0, 0, 0),
        (b"})[e];", 1, 0, 1, 0, 1),
        (b'})[e]+".css",', 1, 1, 0, 0, 7),
        (b'})[e]+".css"+".public";', 1, 1, 0, 0, 7),
        (b'})[e]+".public";', 1, 0, 1, 0, 4),
        (b"})[e]+'.css';", 1, 0, 1, 0, 2),
        (b'})[e] +".css";', 1, 0, 1, 0, 1),
        (b'})[e]+".CSS";', 1, 0, 1, 0, 4),
        (b'})[e]+".c\\ss";', 1, 0, 1, 0, 5),
        (b"/* })[e]; */", 1, 0, 1, 0, 1),
        (b'"})[e];"', 1, 0, 1, 0, 1),
        (b"})[ e ];", 0, 0, 0, 0, 0),
        (b"} )[e];", 0, 0, 0, 0, 0),
        (b"})[f];", 0, 0, 0, 0, 0),
        (b"})[\\u0065];", 0, 0, 0, 0, 0),
        (b"})[e];x=({1:2})[e];", 2, 0, 2, 0, 2),
        (b'})[e]+".css";x=({1:2})[e];', 2, 1, 1, 0, 8),
        (b'})[e];x=({1:2})[e]+".css";', 2, 1, 1, 0, 8),
        (b'})[e];x=({1:2})[e]+".c', 2, 0, 1, 1, 5),
        (b"})[e]+x", 1, 0, 1, 0, 2),
    ],
)
def test_runtime_tail_css_exclusion_is_exact_lexical_shape_and_counts_all_raw_matches(
    tmp_path, suffix, raw, css, other, unknown, checks
):
    bundle, resources = resources_for(tmp_path)
    contents = tail_contents(suffix)
    write_coquery_archive(resources, contents)
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["prefix_byte_checks"] == 31
    assert cap["lookup_scan_performed"] is cap["lookup_scan_complete"] is True
    assert cap["lookup_raw_token_match_count"] == raw == css + other + unknown
    assert cap["lookup_known_css_shape_count"] == css
    assert cap["lookup_other_count"] == other
    assert cap["lookup_continuation_unclassified_count"] == unknown
    assert cap["lookup_classification_byte_checks"] == checks
    assert checks <= 7 * raw
    assert cap["lookup_classification_complete"] is (unknown == 0)
    assert cap["captured_count"] == int(other == 1 and not unknown)
    assert cap["probe_bytes_searched"] + cap["lookup_bytes_searched"] <= 2 * len(
        contents["candidate.js"]
    )
    if other != 1 or unknown:
        assert cap["lookup_candidate_span_start"] is cap["lookup_candidate_span_end"] is None
        assert cap["context_bytes_read"] == 0
    for key in (
        "lookup_raw_token_match_count",
        "lookup_other_count",
        "lookup_classification_byte_checks",
        "lookup_candidate_span_start",
        "prefix_span_start",
        "lookup_scan_start",
    ):
        assert report["runtime_symbol_key_getter_tail_capture"][key] == cap[key]
    for obs in source["runtime_symbol_key_getter_tail_observations"]:
        assert obs["lookup_candidate_in_context"] is True
        assert obs["lexical_context_verified"] is obs["definitions_resolved"] is False
        assert obs["runtime_binding_established"] is obs["mapping_resolved"] is False


@pytest.mark.parametrize("length", range(8))
def test_runtime_tail_matching_css_prefix_at_eof_never_becomes_guessed_other(tmp_path, length):
    bundle, resources = resources_for(tmp_path)
    continuation = b'+".css"'
    write_coquery_archive(resources, tail_contents(b"})[e]" + continuation[:length]))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["lookup_raw_token_match_count"] == 1
    assert cap["lookup_other_count"] == 0
    assert cap["lookup_known_css_shape_count"] == int(length == 7)
    assert cap["lookup_continuation_unclassified_count"] == int(length < 7)
    assert cap["lookup_classification_byte_checks"] == length
    assert cap["lookup_classification_complete"] is (length == 7)
    assert cap["reason"] == (
        "lookup_other_absent_in_selected_suffix"
        if length == 7
        else "lookup_scan_or_classification_incomplete"
    )
    assert cap["lookup_candidate_span_start"] is None
    assert cap["context_bytes_read"] == 0


@pytest.mark.parametrize("offset", [4, 7, 10, 20, 30])
def test_runtime_tail_prefix_is_anchored_exactly_once_with_measured_early_mismatch(
    tmp_path, offset
):
    bundle, resources = resources_for(tmp_path)
    prefix = b'p.u=e=>"assets/async/"+e+"."+({'
    damaged = prefix[:offset] + b"X" + prefix[offset + 1 :]
    contents = tail_contents(before=b"var known={525659:1};", prefix=damaged, map_body=b"1:2")
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["simple_assignment_count"] == 1
    assert cap["prefix_check_performed"] is True and cap["prefix_verified"] is False
    assert cap["prefix_byte_checks"] == offset + 1
    assert cap["reason"] == "getter_prefix_mismatch"
    assert cap["lookup_scan_performed"] is False
    assert cap["lookup_raw_token_match_count"] is cap["lookup_scan_complete"] is None
    assert cap["lookup_bytes_searched"] == cap["context_bytes_read"] == 0


@pytest.mark.parametrize("prefix", [b"p.u=", b"p.u=e=>", b'p.u=e=>"assets/'])
def test_runtime_tail_incomplete_prefix_never_searches_another_location(tmp_path, prefix):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(
        resources, tail_contents(b"", before=b"var m={525659:1};", prefix=prefix, map_body=b"")
    )
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["reason"] == "getter_prefix_unavailable"
    assert cap["prefix_byte_checks"] == len(prefix)
    assert cap["prefix_verified"] is False
    assert cap["lookup_scan_performed"] is False
    assert cap["lookup_other_count"] is None
    assert cap["context_bytes_read"] == 0


@pytest.mark.parametrize(
    "layout",
    [
        "pre-key-other",
        "early-and-later",
        "key-before-opener",
        "key-after-other",
        "early-css",
        "pre-opener-token",
    ],
)
def test_runtime_tail_inventory_precedes_numeric_order_and_never_skips_early_other(
    tmp_path, layout
):
    bundle, resources = resources_for(tmp_path)
    before, body, suffix, after = b"", b"525659:1", b"})[e];", b""
    if layout == "pre-key-other":
        body, suffix = b"nested=({1:2})[e];,525659:1", b";"
    elif layout == "early-and-later":
        body = b"nested=({1:2})[e];,525659:1"
    elif layout == "key-before-opener":
        before, body = b"var known={525659:1};", b"1:2"
    elif layout == "key-after-other":
        after = b"var known={525659:2};"
    elif layout == "early-css":
        body = b'nested=({1:2})[e]+".css",525659:1'
    elif layout == "pre-opener-token":
        before = b"var pre=({1:2})[e];"
    write_coquery_archive(
        resources, tail_contents(suffix, before=before, map_body=body, after=after)
    )
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["lookup_scan_complete"] is cap["lookup_classification_complete"] is True
    if layout == "early-and-later":
        assert cap["lookup_other_count"] == 2
        assert cap["reason"] == "lookup_other_ambiguous"
        assert cap["key_span_between_opener_and_lookup"] is None
    elif layout in ("pre-key-other", "key-before-opener", "key-after-other"):
        assert cap["lookup_other_count"] == 1
        assert cap["key_span_between_opener_and_lookup"] is False
        assert cap["reason"] == "key_not_between_opener_and_lookup"
    else:
        assert cap["lookup_other_count"] == 1
        assert cap["lookup_known_css_shape_count"] == int(layout == "early-css")
        assert cap["key_span_between_opener_and_lookup"] is True
        [obs] = source["runtime_symbol_key_getter_tail_observations"]
        assert obs["lexical_context_verified"] is False
    if layout not in ("early-css", "pre-opener-token"):
        assert cap["lookup_candidate_span_start"] is None
        assert cap["context_bytes_read"] == 0


def test_runtime_tail_two_distant_other_tokens_refuse_without_subset_or_first_hit(tmp_path):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, tail_contents(b"})[e];" + b" " * 60000 + b"x=({1:2})[e];"))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["lookup_other_count"] == 2
    assert cap["lookup_classification_complete"] is True
    assert cap["reason"] == "lookup_other_ambiguous"
    assert cap["lookup_candidate_span_start"] is None
    assert cap["context_bytes_read"] == 0


@pytest.mark.parametrize("damage", ["invalid", "start", "end"])
def test_runtime_tail_utf8_failure_has_no_getter_or_key_fallback(tmp_path, damage):
    bundle, resources = resources_for(tmp_path)
    contents = tail_contents(b" " * 60000 + b"})[e];" + b" " * 40000)
    body = contents["candidate.js"]
    at = body.index(b"})[e]")
    target = (
        at - 100 if damage == "invalid" else at - 16382 if damage == "start" else at + 5 + 16381
    )
    replacement = b"\xff" if damage == "invalid" else "π".encode()
    contents["candidate.js"] = body[:target] + replacement + body[target + len(replacement) :]
    write_coquery_archive(resources, contents)
    legacy = bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")
    assert legacy["runtime_symbol_key_getter_capture"]["captured_count"] == 1
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["reason"] == "context_utf8_unavailable"
    assert cap["context_bytes_read"] == cap["total_runtime_context_bytes_read"] == 32768
    assert cap["captured_count"] == 0
    assert source["runtime_symbol_key_getter_tail_observations"] == []


def test_runtime_tail_entry_end_clipping_does_not_rebalance_unused_budget(tmp_path):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, tail_contents(b" " * 40000 + b"})[e];"))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")["sources"]
    [obs] = source["runtime_symbol_key_getter_tail_observations"]
    assert obs["context_bytes"] == 16387
    assert (
        obs["context_start"] + obs["context_bytes"] == obs["entry"]["offset"] + obs["entry"]["size"]
    )
    assert obs["lookup_candidate_in_context"] is True
    assert obs["getter_candidate_in_context"] is False


@pytest.mark.parametrize("aliases", [2, 3])
def test_runtime_tail_logical_aliases_never_probe_or_pick_identity(tmp_path, aliases):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(
        resources,
        tail_contents(),
        aliases={f"alias-{i}.js": "candidate.js" for i in range(aliases - 1)},
    )
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["logical_candidate_entries"] == aliases
    assert cap["physical_candidate_entries"] == 1
    assert cap["reason"] == "ambiguous_entry_range"
    assert (
        cap["probe_performed"]
        is cap["prefix_check_performed"]
        is cap["lookup_scan_performed"]
        is False
    )
    assert cap["lookup_other_count"] is None
    assert source["runtime_symbol_key_getter_tail_observations"] == []


@pytest.mark.parametrize("sources", [2, 3])
@pytest.mark.parametrize("first_captures", [False, True])
def test_runtime_tail_later_global_ambiguity_never_reprobes_and_retains_actual_work(
    tmp_path, sources, first_captures
):
    bundle, resources = resources_for(tmp_path)
    for i in range(sources):
        suffix = b"})[e];" if i or first_captures else b'})[e]+".css",'
        write_coquery_archive(
            resources, tail_contents(b" " * 20000 + suffix + b" " * 40000), filename=f"{i}.asar"
        )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    root = report["runtime_symbol_key_getter_tail_capture"]
    assert root["reason"] == "global_entry_ambiguity"
    assert root["prefix_byte_checks"] == 31
    assert root["lookup_raw_token_match_count"] == 1
    assert root["context_bytes_read"] == (32768 if first_captures else 0)
    for key in (
        "getter_candidate_span_start",
        "prefix_span_start",
        "lookup_candidate_span_start",
        "key_span_between_opener_and_lookup",
        "lookup_scan_start",
    ):
        assert root[key] is None
    for i, source in enumerate(report["sources"]):
        cap = source["runtime_symbol_key_getter_tail_capture"]
        assert cap["lookup_scan_performed"] is (i == 0)
        assert (
            cap["lookup_candidate_span_start"]
            is cap["prefix_span_start"]
            is cap["getter_candidate_span_start"]
            is None
        )
        assert source["runtime_symbol_key_getter_tail_observations"] == []
        assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0


@pytest.mark.parametrize("policy", [None, "key-v1", "member-v1", "getter-v1"])
def test_runtime_tail_existing_modes_have_no_new_schema_or_lookup_work(tmp_path, policy):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, tail_contents())
    report = bundled_plugin_lifecycle(
        bundle, **({"runtime_context_policy": policy} if policy else {})
    )
    assert "runtime_symbol_key_getter_tail_capture" not in report
    [source] = report["sources"]
    assert "runtime_symbol_key_getter_tail_capture" not in source
    assert "runtime_symbol_key_getter_tail_observations" not in source
    family = (
        "runtime_symbol_key_getter"
        if policy == "getter-v1"
        else "runtime_symbol_key_member"
        if policy == "member-v1"
        else "runtime_symbol_key"
    )
    assert "lookup_scan_performed" not in source[family + "_capture"]
    assert len(source[family + "_observations"]) == 1


@pytest.mark.parametrize("guard", ["key-span", "member-span", "old-ambiguity"])
def test_runtime_tail_old_eligibility_refusals_precede_all_probe_work(tmp_path, guard):
    bundle, resources = resources_for(tmp_path)
    contents = tail_contents()
    if guard == "key-span":
        contents["candidate.js"] += b" " * 40000 + b";var x={525659:2};"
    elif guard == "member-span":
        contents["candidate.js"] += b" " * 40000 + member_runtime_body()
    else:
        contents = {"candidate.js": entry_prefix_body(rpc_count=16) + contents["candidate.js"]}
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["reason"] == (
        "key_span_limit"
        if guard == "key-span"
        else "member_span_limit"
        if guard == "member-span"
        else "old_ambiguities_required"
    )
    assert (
        cap["probe_performed"]
        is cap["prefix_check_performed"]
        is cap["lookup_scan_performed"]
        is False
    )
    assert cap["lookup_other_count"] is cap["prefix_verified"] is None
    assert cap["context_bytes_read"] == 0


@pytest.mark.parametrize("priority", ["rpc", "modules", "loader", "entry-prefix"])
def test_runtime_tail_last_slot_gate_precedes_head_prefix_and_lookup(tmp_path, priority):
    bundle, resources = resources_for(tmp_path)
    base = (
        entry_prefix_body(rpc_count=16)
        if priority == "rpc"
        else public_loader_body(b"{}") + b"var m={P27Z(e,t,n){}};"
        if priority == "modules"
        else public_loader_body()
        if priority == "loader"
        else entry_prefix_body()
    )
    contents = tail_contents()
    if priority == "loader":
        contents = tail_contents(before=base, map_body=b"1:2", after=b" " * 60000)
    elif priority == "entry-prefix":
        contents["baseline.js"] = base + b" " * (60000 - len(base))
    else:
        contents["candidate.js"] = base + contents["candidate.js"]
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["reason"] == "observation_budget"
    assert cap["budget_omitted"] is True
    assert (
        cap["probe_performed"]
        is cap["prefix_check_performed"]
        is cap["lookup_scan_performed"]
        is False
    )
    assert cap["context_bytes_read"] == 0
    assert (
        sum(
            len(source[k])
            for k in (
                "references",
                "module_observations",
                "loader_observations",
                "entry_prefix_observations",
                "runtime_symbol_observations",
                "runtime_symbol_member_observations",
            )
        )
        == 16
    )


@pytest.mark.parametrize("stage", ["broad", "member"])
@pytest.mark.parametrize("bad_utf8", [False, True])
def test_runtime_tail_any_prior_runtime_read_blocks_every_new_probe(tmp_path, stage, bad_utf8):
    bundle, resources = resources_for(tmp_path)
    body = (b"\xff" if bad_utf8 else b"") + member_runtime_body()
    if stage == "member":
        body += b";__rspack_esm_ids;"
    write_coquery_archive(resources, {"prior.js": body}, filename="0.asar")
    write_coquery_archive(resources, tail_contents(), filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    cap = report["sources"][1]["runtime_symbol_key_getter_tail_capture"]
    assert cap["reason"] == "runtime_window_already_read"
    assert (
        cap["probe_performed"]
        is cap["prefix_check_performed"]
        is cap["lookup_scan_performed"]
        is False
    )
    assert cap["context_bytes_read"] == 0
    assert report["runtime_symbol_key_getter_tail_capture"]["total_runtime_context_bytes_read"] > 0


def test_runtime_tail_prefix_window_keeps_separate_budget_and_is_not_discarded(tmp_path):
    bundle, resources = resources_for(tmp_path)
    contents = tail_contents(b" " * 20000 + b"})[e];" + b" " * 40000)
    baseline = entry_prefix_body(rpc_count=14).replace(b"var modules={fGFs(e,t,n){}};", b"")
    contents["prefix.js"] = baseline + b" " * 60000
    write_coquery_archive(resources, contents, filename="0.asar")
    write_coquery_archive(resources, tail_contents(), filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    first = report["sources"][0]
    assert len(first["references"]) == 14
    assert len(first["entry_prefix_observations"]) == 1
    assert first["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert first["runtime_symbol_key_getter_tail_capture"]["context_bytes_read"] == 32768
    assert first["runtime_symbol_key_getter_tail_observations"] == []
    assert (
        report["runtime_symbol_key_getter_tail_capture"]["total_runtime_context_bytes_read"]
        == 32768
    )
    assert report["runtime_symbol_key_getter_tail_capture"]["reason"] == "global_entry_ambiguity"


def test_runtime_tail_earlier_map_never_reopens_when_old_ambiguity_arrives_later(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = entry_prefix_body(rpc_count=16) + tail_contents()["candidate.js"]
    write_coquery_archive(resources, {"candidate.js": body}, filename="0.asar")
    write_coquery_archive(
        resources, {f"other-{i}.js": member_runtime_body() for i in range(3)}, filename="1.asar"
    )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    cap = report["runtime_symbol_key_getter_tail_capture"]
    assert cap["reason"] == "candidate_map_unavailable"
    assert (
        cap["probe_performed"]
        is cap["prefix_check_performed"]
        is cap["lookup_scan_performed"]
        is False
    )
    assert cap["context_bytes_read"] == 0


def test_runtime_tail_partial_map_refuses_in_head_probe_without_lookup_or_unseen_suffix(tmp_path):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    _bundle, resources = resources_for(tmp_path)
    selected = tail_contents(b"})[e];" + b" " * 40000 + b"PRIVATE_UNMAPPED_TAIL")["candidate.js"]
    contents = {f"other-{i}.js": member_runtime_body() for i in range(3)}
    contents["candidate.js"] = selected
    starts = write_coquery_archive(resources, contents)
    mapped = selected.index(b"})[e];") + 6
    source = _plugin_source_references(
        resources,
        resources / "app.asar",
        starts["candidate.js"] + mapped,
        runtime_context_policy="tail-v1",
    )
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["probe_performed"] is True and cap["probe_scan_complete"] is False
    assert cap["prefix_check_performed"] is cap["lookup_scan_performed"] is False
    assert cap["lookup_scan_complete"] is cap["lookup_other_count"] is None
    assert cap["context_bytes_read"] == 0
    assert "PRIVATE_UNMAPPED_TAIL" not in json.dumps(source)


def test_runtime_tail_one_real_open_map_parse_and_only_selected_entry_is_queried(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    contents = tail_contents()
    contents["other-0.js"] += b';p.u=e=>"assets/async/"+e+"."+({1:2})[e];'
    contents["private.bin"] = b"PRIVATE_NONJS_TAIL })[e];"
    files, payload = {}, b""
    for name, body in contents.items():
        files[name] = {"offset": str(len(payload)), "size": len(body)}
        payload += body
    files["nonjs-alias.bin"] = dict(files["candidate.js"])
    files["unpacked.js"] = {"size": 1, "unpacked": True}
    files["linked.js"] = {"link": "unpacked.js"}
    raw = canonical_asar({"files": files}, payload)
    path = resources / "app.asar"
    path.write_bytes(raw)
    original_open, original_map, original_json = Path.open, codex_handoff.mmap.mmap, json.loads
    opened, mapped, parsed = [], [], []

    def observe_open(target, *args, **kwargs):
        assert target == path
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    def observe_json(*args, **kwargs):
        parsed.append(1)
        return original_json(*args, **kwargs)

    # Forward real resource boundaries; no primary observer, matcher or data replacement.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        boundary.setattr(codex_handoff.json, "loads", observe_json)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    assert opened == [path] and mapped == [len(raw)] and parsed == [1]
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_tail_capture"]
    assert cap["probe_bytes_searched"] == len(contents["candidate.js"])
    assert cap["lookup_other_count"] == 1
    [obs] = source["runtime_symbol_key_getter_tail_observations"]
    assert obs["entry"]["relative_path"] == "candidate.js"
    assert "PRIVATE_NONJS_TAIL" not in json.dumps(report)


@pytest.mark.parametrize("state", ["missing", "empty", "nonasar", "unsafe", "overlap"])
def test_runtime_tail_unavailable_indexes_keep_unperformed_fields_null(tmp_path, state):
    bundle, resources = resources_for(tmp_path)
    if state == "empty":
        (resources / "app.asar").write_bytes(b"")
    elif state == "nonasar":
        (resources / "app.js").write_bytes(b"PRIVATE_NONASAR_TAIL })[e];")
    elif state != "missing":
        files = {"target.js": {"offset": "0", "size": 9}}
        if state == "unsafe":
            files = {"../target.js": {"offset": "0", "size": 9}}
        else:
            files["other.js"] = {"offset": "1", "size": 8}
        (resources / "app.asar").write_bytes(canonical_asar({"files": files}, b"p.u=xxxx;"))
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    for cap in [report["runtime_symbol_key_getter_tail_capture"]] + [
        s["runtime_symbol_key_getter_tail_capture"] for s in report["sources"]
    ]:
        assert len(cap) == 64
        assert (
            cap["probe_performed"]
            is cap["prefix_check_performed"]
            is cap["lookup_scan_performed"]
            is False
        )
        assert (
            cap["lookup_other_count"]
            is cap["lookup_scan_complete"]
            is cap["lookup_classification_complete"]
            is cap["prefix_verified"]
            is None
        )
        assert (
            cap["context_bytes_read"]
            == cap["prefix_byte_checks"]
            == cap["lookup_classification_byte_checks"]
            == 0
        )


@pytest.mark.parametrize("policy", ["TAIL-v1", "tail-v2", "UNTRUSTED_TAIL_POLICY"])
def test_runtime_tail_invalid_policy_rejects_before_io_without_echo(tmp_path, monkeypatch, policy):
    bundle, _ = resources_for(tmp_path)

    def forbidden_stat(*args, **kwargs):
        raise AssertionError("Invalid policy must precede filesystem IO")

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "stat", forbidden_stat)
        with pytest.raises(ValueError, match="^Unsupported runtime context policy$"):
            bundled_plugin_lifecycle(bundle, runtime_context_policy=policy)


def test_runtime_tail_real_global_map_cap_blocks_partial_entry_and_later_source(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    other = member_runtime_body()
    selected = tail_contents()["candidate.js"]
    files = {f"other-{i}.js": {"offset": str(i * len(other)), "size": len(other)} for i in range(3)}
    files["candidate.js"] = {"offset": str(3 * len(other)), "size": BYTE_LIMIT + 256}
    framed = canonical_asar({"files": files})
    path = resources / "app.asar"
    with path.open("wb") as stream:
        stream.write(framed + other * 3 + selected)
        stream.seek(BYTE_LIMIT + 1)
        stream.write(b"PRIVATE_TAIL_AFTER_MAP })[e];")
        stream.truncate(len(framed) + 3 * len(other) + BYTE_LIMIT + 256)
    later = resources / "later.asar"
    write_coquery_archive(resources, tail_contents(), filename=later.name)
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != later
        return original_open(target, *args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    first, unread = report["sources"]
    cap = first["runtime_symbol_key_getter_tail_capture"]
    assert first["bytes_scanned"] == BYTE_LIMIT
    assert cap["probe_bytes_searched"] == BYTE_LIMIT - len(framed) - 3 * len(other)
    assert cap["probe_scan_complete"] is False
    assert cap["lookup_scan_performed"] is False and cap["lookup_other_count"] is None
    assert cap["context_bytes_read"] == 0
    assert unread["read_status"] == "byte_budget"
    assert "PRIVATE_TAIL_AFTER_MAP" not in json.dumps(report)


def test_runtime_tail_source_cap_does_not_open_seventeenth_candidate(tmp_path, monkeypatch):
    bundle, resources = resources_for(tmp_path)
    for i in range(16):
        write_coquery_archive(
            resources, {"public.js": b"export const __rspack_esm_ids=[1];"}, filename=f"{i:02}.asar"
        )
    later = resources / "16.asar"
    write_coquery_archive(resources, tail_contents(), filename=later.name)
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != later
        return original_open(target, *args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    assert report["source_limit_reached"] is True and len(report["sources"]) == 16
    cap = report["runtime_symbol_key_getter_tail_capture"]
    assert cap["coverage_complete"] is False
    assert cap["lookup_scan_performed"] is False and cap["lookup_other_count"] is None
    assert cap["context_bytes_read"] == 0


def test_runtime_span_captures_every_other_token_while_legacy_unique_fields_stay_null(tmp_path):
    bundle, resources = resources_for(tmp_path)
    suffix = b" " * 20000 + b"})[e];" + b" " * 100 + b"x=({1:2})[e];"
    suffix += b'c=({3:4})[e]+".css",' + b" " * 40000
    contents = tail_contents(suffix)
    starts = write_coquery_archive(resources, contents)
    legacy = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    assert legacy["runtime_symbol_key_getter_tail_capture"]["reason"] == "lookup_other_ambiguous"
    assert legacy["runtime_symbol_key_getter_tail_capture"]["context_bytes_read"] == 0
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    assert report["runtime_context_selection"] == {
        "policy": "span-v1",
        "key_context": "not_requested",
        "member_context": "not_requested",
        "getter_context": "not_requested",
        "tail_context": "not_requested",
        "runtime_read_limit_bytes": 32768,
    }
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_other_span_capture"]
    assert len(cap) == 70
    assert cap["context_focus"] == "span-v1"
    assert cap["lookup_other_count"] == 2
    assert cap["lookup_known_css_shape_count"] == 1
    assert cap["lookup_raw_token_match_count"] == 3
    assert cap["lookup_classification_byte_checks"] == 9
    body = contents["candidate.js"]
    a = starts["candidate.js"] + body.index(b"})[e];")
    z = starts["candidate.js"] + body.index(b"})[e];", body.index(b"})[e];") + 5) + 5
    assert cap["lookup_other_span_start"] == a
    assert cap["lookup_other_span_end"] == z
    assert cap["lookup_other_span_bytes"] == z - a
    assert cap["lookup_other_span_complete"] is cap["lookup_other_span_within_limit"] is True
    assert cap["key_span_before_other_span"] is True
    assert cap["lookup_candidate_span_start"] is cap["lookup_candidate_span_end"] is None
    assert cap["key_span_between_opener_and_lookup"] is None
    assert cap["ambiguous"] is False
    [obs] = source["runtime_symbol_key_getter_other_span_observations"]
    assert obs["reference_kind"] == "public_p_u_all_other_lookup_span"
    assert obs["lookup_other_count"] == 2
    assert obs["lookup_other_span_start"] == a and obs["lookup_other_span_end"] == z
    assert obs["lookup_other_span_in_context"] is True
    assert obs["lookup_candidate_span_start"] is obs["lookup_candidate_span_end"] is None
    assert obs["lookup_candidate_in_context"] is None
    assert obs["getter_candidate_span_start"] == cap["getter_candidate_span_start"]
    assert obs["getter_candidate_in_context"] is False
    assert obs["context"].count("})[e];") == 2
    assert cap["context_bytes_read"] == cap["total_runtime_context_bytes_read"] == 32768
    assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    for key in (
        "lexical_context_verified",
        "runtime_binding_established",
        "mapping_resolved",
        "definitions_resolved",
    ):
        assert obs[key] is False
    for family in (
        "runtime_symbol_key",
        "runtime_symbol_key_member",
        "runtime_symbol_key_getter",
        "runtime_symbol_key_getter_tail",
    ):
        assert family + "_capture" not in report and family + "_capture" not in source
        assert family + "_observations" not in source


def span_contents(length=100, *, padding=20000, after=b" " * 40000):
    tokens = b"})[e]" if length == 5 else b"})[e]" + b" " * (length - 10) + b"})[e]"
    return tail_contents(b" " * padding + tokens + b";" + after)


@pytest.mark.parametrize("length", [5, 10, 100, 32767, 32768, 32769, 90000])
def test_runtime_span_full_width_boundaries_preserve_every_endpoint_without_subset(
    tmp_path, length
):
    bundle, resources = resources_for(tmp_path)
    contents = span_contents(length)
    starts = write_coquery_archive(resources, contents)
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_other_span_capture"]
    a = starts["candidate.js"] + contents["candidate.js"].index(b"})[e]")
    assert cap["lookup_other_span_start"] == a
    assert cap["lookup_other_span_end"] == a + length
    assert cap["lookup_other_span_bytes"] == length
    assert cap["lookup_other_span_complete"] is True
    assert cap["lookup_other_count"] == (1 if length == 5 else 2)
    assert cap["lookup_other_span_within_limit"] is (length <= 32768)
    if length > 32768:
        assert cap["reason"] == "lookup_other_span_limit"
        assert cap["context_bytes_read"] == 0
        assert source["runtime_symbol_key_getter_other_span_observations"] == []
    else:
        [obs] = source["runtime_symbol_key_getter_other_span_observations"]
        assert obs["lookup_other_span_in_context"] is True
        assert (
            obs["context_start"] <= a and a + length <= obs["context_start"] + obs["context_bytes"]
        )
        assert cap["context_bytes_read"] == cap["total_runtime_context_bytes_read"] == 32768
        if length == 32768:
            assert obs["context_start"] == a and obs["context_bytes"] == length
        if length == 5:
            assert obs["lookup_candidate_span_start"] == a
            assert obs["lookup_candidate_in_context"] is True
        else:
            assert obs["lookup_candidate_span_start"] is obs["lookup_candidate_in_context"] is None
    for key in (
        "lookup_other_span_start",
        "lookup_other_span_end",
        "lookup_other_span_bytes",
        "lookup_other_span_within_limit",
        "key_span_before_other_span",
        "lookup_other_span_complete",
    ):
        assert report["runtime_symbol_key_getter_other_span_capture"][key] == cap[key]


@pytest.mark.parametrize("count", [1, 2, 3, 7])
def test_runtime_span_never_clamps_other_count_and_keeps_classifier_byte_checks(tmp_path, count):
    bundle, resources = resources_for(tmp_path)
    suffix = b" ; ".join([b"})[e]"] * count) + b';c=({1:2})[e]+".css",'
    contents = tail_contents(suffix)
    write_coquery_archive(resources, contents)
    old = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    new = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    previous = old["runtime_symbol_key_getter_tail_capture"]
    cap = new["runtime_symbol_key_getter_other_span_capture"]
    assert cap["lookup_other_count"] == count
    assert cap["lookup_raw_token_match_count"] == count + 1
    assert cap["lookup_known_css_shape_count"] == 1
    assert cap["lookup_other_span_bytes"] == count * 5 + (count - 1) * 3
    assert cap["lookup_classification_byte_checks"] == count + 7
    for key in (
        "probe_bytes_searched",
        "classification_byte_checks",
        "raw_token_match_count",
        "prefix_byte_checks",
        "lookup_bytes_searched",
        "lookup_classification_byte_checks",
        "lookup_candidate_span_start",
        "lookup_candidate_span_end",
        "key_span_between_opener_and_lookup",
    ):
        assert cap[key] == previous[key]
    [obs] = new["sources"][0]["runtime_symbol_key_getter_other_span_observations"]
    assert obs["lookup_other_count"] == count
    assert obs["lexical_context_verified"] is obs["mapping_resolved"] is False


def test_runtime_span_far_third_other_refuses_even_when_first_two_would_fit(tmp_path):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(
        resources, tail_contents(b"})[e];x=({1:2})[e];" + b" " * 50000 + b"y=({3:4})[e];")
    )
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_span_capture"]
    assert cap["lookup_other_count"] == 3
    assert cap["lookup_other_span_bytes"] > 50000
    assert cap["lookup_other_span_within_limit"] is False
    assert cap["reason"] == "lookup_other_span_limit"
    assert cap["context_bytes_read"] == 0
    assert source["runtime_symbol_key_getter_other_span_observations"] == []


@pytest.mark.parametrize(
    "layout",
    [
        "unique-prekey",
        "early-and-late",
        "key-before-opener",
        "key-after-span",
        "ordered",
        "pre-opener-token",
    ],
)
def test_runtime_span_numeric_order_is_information_only_and_never_filters_early_other(
    tmp_path, layout
):
    bundle, resources = resources_for(tmp_path)
    before, body, suffix, after = b"", b"525659:1", b"})[e];", b""
    if layout == "unique-prekey":
        body, suffix = b"n=({1:2})[e];,525659:1", b";"
    elif layout == "early-and-late":
        body = b"n=({1:2})[e];,525659:1"
    elif layout == "key-before-opener":
        before, body = b"var m={525659:1};", b"1:2"
    elif layout == "key-after-span":
        after = b"var m={525659:2};"
    elif layout == "pre-opener-token":
        before = b"var p0=({1:2})[e];"
    contents = tail_contents(suffix, before=before, map_body=body, after=after)
    starts = write_coquery_archive(resources, contents)
    old = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    new = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    previous = old["runtime_symbol_key_getter_tail_capture"]
    cap = new["runtime_symbol_key_getter_other_span_capture"]
    [obs] = new["sources"][0]["runtime_symbol_key_getter_other_span_observations"]
    assert cap["key_span_before_other_span"] is (layout in ("ordered", "pre-opener-token"))
    assert cap["lookup_candidate_span_start"] == previous["lookup_candidate_span_start"]
    assert (
        cap["key_span_between_opener_and_lookup"] == previous["key_span_between_opener_and_lookup"]
    )
    if layout == "early-and-late":
        assert cap["lookup_other_count"] == 2
        assert obs["context"].count("})[e]") == 2
        assert obs["lookup_candidate_in_context"] is None
    elif layout not in ("ordered", "pre-opener-token"):
        assert cap["key_span_between_opener_and_lookup"] is False
        assert obs["lookup_candidate_span_start"] is obs["lookup_candidate_in_context"] is None
    if layout == "pre-opener-token":
        assert cap["lookup_other_count"] == 1
        assert cap["lookup_other_span_start"] > starts["candidate.js"] + contents[
            "candidate.js"
        ].index(b"})[e]")
    assert obs["lookup_other_span_in_context"] is True
    assert obs["definitions_resolved"] is obs["runtime_binding_established"] is False


@pytest.mark.parametrize(
    "suffix,complete,other",
    [
        (b";", True, 0),
        (b'})[e]+".css",', True, 0),
        (b"})[e]", False, 0),
        (b'})[e]+".c', False, 0),
        (b'})[e];x=({1:2})[e]+".c', False, 1),
        (b"})[ e ];", True, 0),
    ],
)
def test_runtime_span_empty_or_incomplete_inventory_has_no_complete_span_or_context(
    tmp_path, suffix, complete, other
):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, tail_contents(suffix))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_span_capture"]
    assert cap["lookup_other_count"] == other
    assert cap["lookup_other_span_complete"] is complete
    for key in (
        "lookup_other_span_start",
        "lookup_other_span_end",
        "lookup_other_span_bytes",
        "lookup_other_span_within_limit",
        "key_span_before_other_span",
    ):
        assert cap[key] is None
    assert cap["context_bytes_read"] == 0
    assert source["runtime_symbol_key_getter_other_span_observations"] == []


@pytest.mark.parametrize(
    "suffix",
    [
        b'/* })[e]; */"})[e];"',
        b"})[e]+'.css';x=({1:2})[e] +\".css\";",
        b'})[e]+".css"+".public";x=({1:2})[e];',
    ],
)
def test_runtime_span_keeps_exact_css_shapes_and_comments_strings_unverified(tmp_path, suffix):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, tail_contents(suffix))
    old = bundled_plugin_lifecycle(bundle, runtime_context_policy="tail-v1")
    new = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    previous = old["runtime_symbol_key_getter_tail_capture"]
    cap = new["runtime_symbol_key_getter_other_span_capture"]
    for key in (
        "lookup_raw_token_match_count",
        "lookup_other_count",
        "lookup_known_css_shape_count",
        "lookup_continuation_unclassified_count",
        "lookup_classification_byte_checks",
    ):
        assert cap[key] == previous[key]
    [obs] = new["sources"][0]["runtime_symbol_key_getter_other_span_observations"]
    for key in (
        "lexical_context_verified",
        "runtime_binding_established",
        "mapping_resolved",
        "definitions_resolved",
    ):
        assert obs[key] is False


@pytest.mark.parametrize("damage", ["invalid", "start", "end"])
def test_runtime_span_utf8_fails_once_without_smaller_span_or_focus_fallback(tmp_path, damage):
    bundle, resources = resources_for(tmp_path)
    contents = span_contents(100, padding=60000)
    body = contents["candidate.js"]
    a = body.index(b"})[e]")
    z = a + 100
    target = a - 100 if damage == "invalid" else a - 16335 if damage == "start" else z + 16333
    replacement = b"\xff" if damage == "invalid" else "π".encode()
    contents["candidate.js"] = body[:target] + replacement + body[target + len(replacement) :]
    write_coquery_archive(resources, contents)
    assert (
        bundled_plugin_lifecycle(bundle, runtime_context_policy="getter-v1")[
            "runtime_symbol_key_getter_capture"
        ]["captured_count"]
        == 1
    )
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_span_capture"]
    assert cap["lookup_other_span_bytes"] == 100
    assert cap["lookup_other_span_within_limit"] is True
    assert cap["context_bytes_read"] == cap["total_runtime_context_bytes_read"] == 32768
    assert cap["reason"] == "context_utf8_unavailable"
    assert source["runtime_symbol_key_getter_other_span_observations"] == []


@pytest.mark.parametrize("edge", ["whole-small-entry", "entry-end"])
def test_runtime_span_clipping_never_rebalances_unused_bytes(tmp_path, edge):
    bundle, resources = resources_for(tmp_path)
    contents = span_contents(100, padding=0 if edge == "whole-small-entry" else 40000, after=b"")
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")["sources"]
    [obs] = source["runtime_symbol_key_getter_other_span_observations"]
    assert obs["context_bytes"] == (
        len(contents["candidate.js"]) if edge == "whole-small-entry" else 16435
    )
    assert (
        obs["context_start"] + obs["context_bytes"] == obs["entry"]["offset"] + obs["entry"]["size"]
    )
    assert obs["lookup_other_span_in_context"] is True
    if edge == "whole-small-entry":
        assert obs["context_start"] == obs["entry"]["offset"]
        assert (
            obs["getter_candidate_in_context"]
            is obs["member_span_in_context"]
            is obs["key_span_in_context"]
            is True
        )


@pytest.mark.parametrize("aliases", [2, 3])
def test_runtime_span_alias_ownership_blocks_all_span_work_and_identity(tmp_path, aliases):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(
        resources,
        span_contents(),
        aliases={f"alias-{i}.js": "candidate.js" for i in range(aliases - 1)},
    )
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_span_capture"]
    assert cap["reason"] == "ambiguous_entry_range"
    assert cap["logical_candidate_entries"] == aliases and cap["physical_candidate_entries"] == 1
    assert cap["lookup_scan_performed"] is False
    assert cap["lookup_other_span_complete"] is cap["lookup_other_span_start"] is None
    assert source["runtime_symbol_key_getter_other_span_observations"] == []


@pytest.mark.parametrize("sources", [2, 3])
@pytest.mark.parametrize("first_fits", [False, True])
def test_runtime_span_later_global_ambiguity_discards_only_new_span_and_never_rescans(
    tmp_path, sources, first_fits
):
    bundle, resources = resources_for(tmp_path)
    for i in range(sources):
        write_coquery_archive(
            resources, span_contents(100 if i or first_fits else 50000), filename=f"{i}.asar"
        )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    root = report["runtime_symbol_key_getter_other_span_capture"]
    assert root["reason"] == "global_entry_ambiguity"
    assert root["lookup_other_count"] == 2 and root["lookup_other_span_complete"] is True
    assert (
        root["context_bytes_read"]
        == root["total_runtime_context_bytes_read"]
        == (32768 if first_fits else 0)
    )
    for key in (
        "lookup_other_span_start",
        "lookup_other_span_end",
        "lookup_other_span_bytes",
        "lookup_other_span_within_limit",
        "key_span_before_other_span",
        "lookup_candidate_span_start",
        "getter_candidate_span_start",
    ):
        assert root[key] is None
    for i, source in enumerate(report["sources"]):
        cap = source["runtime_symbol_key_getter_other_span_capture"]
        assert cap["lookup_scan_performed"] is (i == 0)
        assert cap["lookup_other_span_start"] is cap["lookup_other_span_end"] is None
        assert cap["context_bytes_read"] == (32768 if first_fits and i == 0 else 0)
        assert source["runtime_symbol_key_getter_other_span_observations"] == []
        assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0


@pytest.mark.parametrize("priority", ["rpc", "modules", "loader", "entry-prefix"])
def test_runtime_span_last_slot_gate_precedes_any_new_probe_or_aggregation(tmp_path, priority):
    bundle, resources = resources_for(tmp_path)
    base = (
        entry_prefix_body(rpc_count=16)
        if priority == "rpc"
        else public_loader_body(b"{}") + b"var m={P27Z(e,t,n){}};"
        if priority == "modules"
        else public_loader_body()
        if priority == "loader"
        else entry_prefix_body()
    )
    contents = span_contents()
    if priority == "loader":
        contents = tail_contents(
            b"})[e];x=({1:2})[e];", before=base, map_body=b"1:2", after=b" " * 60000
        )
    elif priority == "entry-prefix":
        contents["baseline.js"] = base + b" " * (60000 - len(base))
    else:
        contents["candidate.js"] = base + contents["candidate.js"]
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_span_capture"]
    assert cap["reason"] == "observation_budget" and cap["budget_omitted"] is True
    assert cap["probe_performed"] is cap["lookup_scan_performed"] is False
    assert cap["lookup_other_span_complete"] is None and cap["context_bytes_read"] == 0
    assert (
        sum(
            len(source[k])
            for k in (
                "references",
                "module_observations",
                "loader_observations",
                "entry_prefix_observations",
                "runtime_symbol_observations",
                "runtime_symbol_member_observations",
            )
        )
        == 16
    )


@pytest.mark.parametrize("stage", ["broad", "member"])
@pytest.mark.parametrize("bad_utf8", [False, True])
def test_runtime_span_spent_old_runtime_read_prevents_all_new_work(tmp_path, stage, bad_utf8):
    bundle, resources = resources_for(tmp_path)
    body = (b"\xff" if bad_utf8 else b"") + member_runtime_body()
    if stage == "member":
        body += b";__rspack_esm_ids;"
    write_coquery_archive(resources, {"prior.js": body}, filename="0.asar")
    write_coquery_archive(resources, span_contents(), filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    cap = report["sources"][1]["runtime_symbol_key_getter_other_span_capture"]
    assert cap["reason"] == "runtime_window_already_read"
    assert cap["probe_performed"] is cap["lookup_scan_performed"] is False
    assert cap["lookup_other_span_complete"] is None
    assert cap["context_bytes_read"] == 0
    assert (
        report["runtime_symbol_key_getter_other_span_capture"]["total_runtime_context_bytes_read"]
        > 0
    )


@pytest.mark.parametrize("guard", ["key-span", "member-span", "old-ambiguity"])
def test_runtime_span_keeps_key_and_all_member_length_guards(tmp_path, guard):
    bundle, resources = resources_for(tmp_path)
    contents = span_contents()
    if guard == "key-span":
        contents["candidate.js"] += b";var m={525659:2};"
    elif guard == "member-span":
        contents["candidate.js"] += member_runtime_body()
    else:
        contents = {"candidate.js": entry_prefix_body(rpc_count=16) + contents["candidate.js"]}
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_span_capture"]
    assert cap["reason"] == (
        "key_span_limit"
        if guard == "key-span"
        else "member_span_limit"
        if guard == "member-span"
        else "old_ambiguities_required"
    )
    assert cap["probe_performed"] is cap["lookup_scan_performed"] is False
    assert cap["lookup_other_span_start"] is None


def test_runtime_span_partial_entry_and_unavailable_earlier_map_never_reopen(tmp_path):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    bundle, resources = resources_for(tmp_path)
    body = span_contents()["candidate.js"]
    contents = {f"other-{i}.js": member_runtime_body() for i in range(3)}
    contents["candidate.js"] = body
    starts = write_coquery_archive(resources, contents)
    mapped = body.index(b"})[e]") + 5
    source = _plugin_source_references(
        resources,
        resources / "app.asar",
        starts["candidate.js"] + mapped,
        runtime_context_policy="span-v1",
    )
    cap = source["runtime_symbol_key_getter_other_span_capture"]
    assert cap["probe_scan_complete"] is False and cap["lookup_scan_performed"] is False
    assert cap["lookup_other_span_complete"] is cap["lookup_other_span_start"] is None
    (resources / "app.asar").unlink()
    write_coquery_archive(
        resources, {"candidate.js": entry_prefix_body(rpc_count=16) + body}, filename="0.asar"
    )
    write_coquery_archive(
        resources, {f"other-{i}.js": member_runtime_body() for i in range(3)}, filename="1.asar"
    )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    assert (
        report["runtime_symbol_key_getter_other_span_capture"]["reason"]
        == "candidate_map_unavailable"
    )
    assert (
        report["runtime_symbol_key_getter_other_span_capture"]["lookup_other_span_complete"] is None
    )
    assert report["runtime_symbol_key_getter_other_span_capture"]["context_bytes_read"] == 0


def test_runtime_span_separate_entry_prefix_budget_survives_later_ambiguity(tmp_path):
    bundle, resources = resources_for(tmp_path)
    contents = span_contents()
    baseline = entry_prefix_body(rpc_count=14).replace(b"var modules={fGFs(e,t,n){}};", b"")
    contents["prefix.js"] = baseline + b" " * 60000
    write_coquery_archive(resources, contents, filename="0.asar")
    write_coquery_archive(resources, span_contents(), filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    first = report["sources"][0]
    assert len(first["references"]) == 14 and len(first["entry_prefix_observations"]) == 1
    assert first["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert first["runtime_symbol_key_getter_other_span_capture"]["context_bytes_read"] == 32768
    assert first["runtime_symbol_key_getter_other_span_observations"] == []
    assert (
        report["runtime_symbol_key_getter_other_span_capture"]["total_runtime_context_bytes_read"]
        == 32768
    )


def test_runtime_span_reuses_single_real_open_map_parse_and_only_selected_offsets(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    contents = span_contents()
    contents["other-0.js"] += b";x=({1:2})[e];y=({3:4})[e];"
    contents["private.bin"] = b"PRIVATE_OTHER_SPAN })[e];"
    files, payload = {}, b""
    for name, body in contents.items():
        files[name] = {"offset": str(len(payload)), "size": len(body)}
        payload += body
    files["nonjs-alias.bin"] = dict(files["candidate.js"])
    files["unpacked.js"] = {"size": 1, "unpacked": True}
    files["linked.js"] = {"link": "unpacked.js"}
    raw = canonical_asar({"files": files}, payload)
    path = resources / "app.asar"
    path.write_bytes(raw)
    original_open, original_map, original_json = Path.open, codex_handoff.mmap.mmap, json.loads
    opened, mapped, parsed = [], [], []

    def observe_open(target, *args, **kwargs):
        assert target == path
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    def observe_json(*args, **kwargs):
        parsed.append(1)
        return original_json(*args, **kwargs)

    # Observe real file/mapping/parser boundaries, never substitute primary matching/data.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        boundary.setattr(codex_handoff.json, "loads", observe_json)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    assert opened == [path] and mapped == [len(raw)] and parsed == [1]
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_other_span_capture"]
    assert cap["probe_bytes_searched"] == len(contents["candidate.js"])
    assert cap["lookup_other_count"] == 2 and cap["lookup_other_span_bytes"] == 100
    [obs] = source["runtime_symbol_key_getter_other_span_observations"]
    assert obs["entry"]["relative_path"] == "candidate.js"
    assert "PRIVATE_OTHER_SPAN" not in json.dumps(report)


@pytest.mark.parametrize("state", ["missing", "empty", "nonasar", "unsafe", "overlap"])
def test_runtime_span_unparsed_states_keep_all_new_unknowns_null(tmp_path, state):
    bundle, resources = resources_for(tmp_path)
    if state == "empty":
        (resources / "app.asar").write_bytes(b"")
    elif state == "nonasar":
        (resources / "app.js").write_bytes(b"PRIVATE_SPAN_NONASAR })[e];")
    elif state != "missing":
        files = {"target.js": {"offset": "0", "size": 9}}
        if state == "unsafe":
            files = {"../target.js": {"offset": "0", "size": 9}}
        else:
            files["other.js"] = {"offset": "1", "size": 8}
        (resources / "app.asar").write_bytes(canonical_asar({"files": files}, b"p.u=xxxx;"))
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    for cap in [report["runtime_symbol_key_getter_other_span_capture"]] + [
        s["runtime_symbol_key_getter_other_span_capture"] for s in report["sources"]
    ]:
        assert len(cap) == 70
        for key in (
            "lookup_other_span_start",
            "lookup_other_span_end",
            "lookup_other_span_bytes",
            "lookup_other_span_within_limit",
            "lookup_other_span_complete",
            "key_span_before_other_span",
        ):
            assert cap[key] is None
        assert cap["probe_performed"] is cap["lookup_scan_performed"] is False
        assert cap["context_bytes_read"] == 0


@pytest.mark.parametrize("policy", [None, "key-v1", "member-v1", "getter-v1", "tail-v1"])
def test_runtime_span_existing_selections_have_no_span_fields_or_family(tmp_path, policy):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, span_contents())
    report = bundled_plugin_lifecycle(
        bundle, **({"runtime_context_policy": policy} if policy else {})
    )
    assert "runtime_symbol_key_getter_other_span_capture" not in report
    [source] = report["sources"]
    assert "runtime_symbol_key_getter_other_span_capture" not in source
    assert "runtime_symbol_key_getter_other_span_observations" not in source
    family = (
        "runtime_symbol_key_getter_tail"
        if policy == "tail-v1"
        else "runtime_symbol_key_getter"
        if policy == "getter-v1"
        else "runtime_symbol_key_member"
        if policy == "member-v1"
        else "runtime_symbol_key"
    )
    assert "lookup_other_span_complete" not in source[family + "_capture"]
    if policy == "tail-v1":
        assert source[family + "_capture"]["reason"] == "lookup_other_ambiguous"
        assert source[family + "_capture"]["context_bytes_read"] == 0


@pytest.mark.parametrize("policy", ["SPAN-v1", "span-v2", "UNTRUSTED_SPAN_POLICY"])
def test_runtime_span_invalid_policy_rejects_before_io_without_echo(tmp_path, monkeypatch, policy):
    bundle, _ = resources_for(tmp_path)

    def forbidden_stat(*args, **kwargs):
        raise AssertionError("Invalid policy must precede filesystem IO")

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "stat", forbidden_stat)
        with pytest.raises(ValueError, match="^Unsupported runtime context policy$"):
            bundled_plugin_lifecycle(bundle, runtime_context_policy=policy)


def test_runtime_span_real_map_cap_never_aggregates_partial_entry_or_opens_later_source(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    other = member_runtime_body()
    selected = span_contents()["candidate.js"]
    files = {f"other-{i}.js": {"offset": str(i * len(other)), "size": len(other)} for i in range(3)}
    files["candidate.js"] = {"offset": str(3 * len(other)), "size": BYTE_LIMIT + 256}
    framed = canonical_asar({"files": files})
    path = resources / "app.asar"
    with path.open("wb") as stream:
        stream.write(framed + other * 3 + selected)
        stream.seek(BYTE_LIMIT + 1)
        stream.write(b"PRIVATE_SPAN_AFTER_MAP })[e];")
        stream.truncate(len(framed) + 3 * len(other) + BYTE_LIMIT + 256)
    later = resources / "later.asar"
    write_coquery_archive(resources, span_contents(), filename=later.name)
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != later
        return original_open(target, *args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    first, unread = report["sources"]
    cap = first["runtime_symbol_key_getter_other_span_capture"]
    assert first["bytes_scanned"] == BYTE_LIMIT
    assert cap["probe_bytes_searched"] == BYTE_LIMIT - len(framed) - 3 * len(other)
    assert cap["probe_scan_complete"] is False and cap["lookup_scan_performed"] is False
    assert cap["lookup_other_span_complete"] is cap["lookup_other_span_start"] is None
    assert cap["context_bytes_read"] == 0 and unread["read_status"] == "byte_budget"
    assert "PRIVATE_SPAN_AFTER_MAP" not in json.dumps(report)


def test_runtime_span_source_cap_does_not_open_seventeenth_candidate(tmp_path, monkeypatch):
    bundle, resources = resources_for(tmp_path)
    for i in range(16):
        write_coquery_archive(
            resources, {"public.js": b"export const __rspack_esm_ids=[1];"}, filename=f"{i:02}.asar"
        )
    later = resources / "16.asar"
    write_coquery_archive(resources, span_contents(), filename=later.name)
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != later
        return original_open(target, *args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="span-v1")
    assert report["source_limit_reached"] is True and len(report["sources"]) == 16
    cap = report["runtime_symbol_key_getter_other_span_capture"]
    assert cap["lookup_other_span_complete"] is None and cap["context_bytes_read"] == 0


def test_runtime_pair_two_funded_segments_expose_16_records_and_17_excerpts(tmp_path):
    bundle, resources = resources_for(tmp_path)
    contents = span_contents(50069, padding=60000)
    contents["prior.js"] = (
        b"'plugin/install';" * 7 + b"'plugin/installed';" * 7 + b"var modules={fGFs(e,t,n){}};"
    )
    starts = write_coquery_archive(resources, contents)
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")
    assert report["runtime_context_selection"] == {
        "policy": "pair-v1",
        "key_context": "not_requested",
        "member_context": "not_requested",
        "getter_context": "not_requested",
        "tail_context": "not_requested",
        "span_context": "not_requested",
        "runtime_read_limit_bytes": 32768,
        "pair_segment_limit_bytes": 16384,
        "pair_segment_count_limit": 2,
        "pair_read_attempt_limit": 2,
        "record_budget_policy": "pair_entry_group_exception_v1",
    }
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert len(cap) == 88
    assert len(source["references"]) == 14 and len(source["module_observations"]) == 1
    assert cap["record_budget_policy"] == "pair_entry_group_exception_v1"
    assert cap["combined_records_exported"] == 16
    assert cap["combined_context_segments_exported"] == 17
    assert cap["combined_record_limit_per_source"] == 16
    assert cap["combined_context_segment_limit_per_source"] == 17
    assert cap["pair_record_slot_cost"] == 1 and cap["pair_context_segment_cost"] == 2
    assert cap["pair_read_attempts"] == cap["pair_decoded_segment_count"] == 2
    assert cap["pair_captured_segment_count"] == cap["pair_planned_segment_count"] == 2
    assert cap["captured_count"] == 1
    assert cap["context_bytes_read"] == cap["total_runtime_context_bytes_read"] == 32768
    assert cap["lookup_other_span_bytes"] == 50069
    assert cap["lookup_other_span_within_limit"] is False
    assert cap["lookup_candidate_span_start"] is cap["key_span_between_opener_and_lookup"] is None
    assert cap["ambiguous"] is False and cap["pair_eligible"] is True
    [group] = source["runtime_symbol_key_getter_other_pair_observations"]
    assert "context" not in group and group["reference_kind"] == "public_p_u_exact_two_other_pair"
    assert group["all_other_tokens_covered"] is True
    assert group["full_other_span_context_covered"] is False
    segments = group["segments"]
    assert len(segments) == 2
    a = starts["candidate.js"] + contents["candidate.js"].index(b"})[e]")
    expected = [(a, a + 5), (a + 50064, a + 50069)]
    for i, (segment, (lo, hi), row) in enumerate(
        zip(segments, expected, cap["pair_segments"], strict=True)
    ):
        assert segment["segment_index"] == i
        assert segment["token_span_start"] == lo and segment["token_span_end"] == hi
        assert segment["context_start"] == lo - 8189
        assert segment["context_bytes"] == segment["context_limit_bytes"] == 16384
        assert segment["token_in_context"] is segment["context_utf8_lossless"] is True
        assert segment["context"].encode()[8189:8194] == b"})[e]"
        assert row["context_bytes_read"] == 16384 and row["read_attempted"] is True
        assert row["utf8_status"] == "lossless" and "context" not in row
    assert (
        segments[0]["context_start"] + segments[0]["context_bytes"] <= segments[1]["context_start"]
    )
    assert group["pair_context_gap_bytes"] > 0
    for key in (
        "lexical_context_verified",
        "runtime_binding_established",
        "mapping_resolved",
        "definitions_resolved",
    ):
        assert group[key] is False
    root = report["runtime_symbol_key_getter_other_pair_capture"]
    for key in (
        "pair_read_attempts",
        "context_bytes_read",
        "combined_records_exported",
        "combined_context_segments_exported",
        "pair_captured_segment_count",
    ):
        assert root[key] == cap[key]


def pair_contents(length=50069, *, padding=60000, after=b" " * 40000):
    return span_contents(length, padding=padding, after=after)


@pytest.mark.parametrize("count", [0, 1, 3, 7])
def test_runtime_pair_requires_exactly_two_and_never_uses_extrema_subset(tmp_path, count):
    bundle, resources = resources_for(tmp_path)
    suffix = b" ; ".join([b"})[e]"] * count) + b";" if count else b'})[e]+".css",'
    write_coquery_archive(resources, tail_contents(suffix))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["lookup_other_count"] == count
    assert cap["reason"] == "pair_requires_exactly_two_other"
    assert cap["pair_eligible"] is False and cap["pair_planned_segment_count"] == 0
    assert (
        cap["pair_read_attempts"]
        == cap["pair_captured_segment_count"]
        == cap["context_bytes_read"]
        == 0
    )
    assert source["runtime_symbol_key_getter_other_pair_observations"] == []
    assert all(row["token_span_start"] is None for row in cap["pair_segments"])


@pytest.mark.parametrize("length", [10, 100, 32767, 32768, 32769, 50069, 90000])
def test_runtime_pair_wide_boundary_and_disjoint_independent_caps(tmp_path, length):
    bundle, resources = resources_for(tmp_path)
    contents = pair_contents(length)
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["lookup_other_span_bytes"] == length
    assert cap["lookup_other_span_within_limit"] is (length <= 32768)
    if length <= 32768:
        assert cap["reason"] == "pair_requires_wide_span"
        assert cap["pair_read_attempts"] == cap["context_bytes_read"] == 0
        assert source["runtime_symbol_key_getter_other_pair_observations"] == []
    else:
        [group] = source["runtime_symbol_key_getter_other_pair_observations"]
        first, second = group["segments"]
        assert cap["pair_read_attempts"] == cap["pair_decoded_segment_count"] == 2
        assert cap["pair_captured_segment_count"] == 2 and cap["captured_count"] == 1
        assert (
            cap["context_bytes_read"] == sum(s["context_bytes"] for s in group["segments"]) == 32768
        )
        assert first["context_start"] + first["context_bytes"] <= second["context_start"]
        assert group["full_other_span_context_covered"] is False
        assert (
            group["pair_context_gap_bytes"]
            == second["context_start"] - first["context_start"] - first["context_bytes"]
        )
        assert (
            cap["lookup_candidate_span_start"] is cap["key_span_between_opener_and_lookup"] is None
        )
        assert (
            cap["combined_records_exported"] == 1 and cap["combined_context_segments_exported"] == 2
        )
        for segment in group["segments"]:
            assert segment["context_bytes"] <= 16384
            assert segment["token_in_context"] is True


@pytest.mark.parametrize("ending", [b"", b" " * 100, b" " * 8190])
def test_runtime_pair_second_clip_never_borrows_first_or_unused_bytes(tmp_path, ending):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, pair_contents(after=ending))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    [group] = source["runtime_symbol_key_getter_other_pair_observations"]
    first, second = group["segments"]
    assert first["context_bytes"] == 16384
    assert second["context_bytes"] == min(16384, 8189 + 5 + 1 + len(ending))
    assert cap["context_bytes_read"] == first["context_bytes"] + second["context_bytes"] <= 32768
    assert cap["pair_read_attempts"] == 2
    assert (
        second["context_start"] + second["context_bytes"]
        <= group["entry"]["offset"] + group["entry"]["size"]
    )


@pytest.mark.parametrize("failed_segment", [0, 1])
@pytest.mark.parametrize("damage", ["invalid", "start", "end"])
def test_runtime_pair_utf8_failures_are_two_funded_attempts_not_retry_or_partial_export(
    tmp_path, failed_segment, damage
):
    bundle, resources = resources_for(tmp_path)
    contents = pair_contents()
    body = contents["candidate.js"]
    first = body.index(b"})[e]")
    token = first if failed_segment == 0 else first + 50064
    at = (
        token - 100
        if damage == "invalid"
        else token - 8190
        if damage == "start"
        else token + 5 + 8189
    )
    replacement = b"\xff" if damage == "invalid" else "π".encode()
    body = body[:at] + replacement + body[at + len(replacement) :]
    marker = b"PRIVATE_FIRST_PAIR_SEGMENT"
    body = body[: first + 100] + marker + body[first + 100 + len(marker) :]
    contents["candidate.js"] = body
    write_coquery_archive(resources, contents)
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["reason"] == (
        "pair_first_context_utf8_unavailable"
        if failed_segment == 0
        else "pair_second_context_utf8_unavailable"
    )
    assert cap["pair_eligible"] is True and cap["pair_planned_segment_count"] == 2
    assert cap["pair_read_attempts"] == failed_segment + 1
    assert cap["pair_decoded_segment_count"] == failed_segment
    assert (
        cap["context_bytes_read"]
        == cap["total_runtime_context_bytes_read"]
        == (failed_segment + 1) * 16384
    )
    assert cap["captured_count"] == cap["pair_captured_segment_count"] == 0
    assert source["runtime_symbol_key_getter_other_pair_observations"] == []
    assert "PRIVATE_FIRST_PAIR_SEGMENT" not in json.dumps(report)
    for i, row in enumerate(cap["pair_segments"]):
        assert "context" not in row
        assert row["read_attempted"] is (i <= failed_segment)
        assert row["context_bytes_read"] == (16384 if i <= failed_segment else 0)
        assert row["utf8_status"] == (
            "unavailable"
            if i == failed_segment
            else "lossless"
            if i < failed_segment
            else "not_attempted"
        )
    assert cap["combined_records_exported"] == cap["combined_context_segments_exported"] == 0
    root = report["runtime_symbol_key_getter_other_pair_capture"]
    for key in (
        "pair_read_attempts",
        "pair_decoded_segment_count",
        "pair_captured_segment_count",
        "context_bytes_read",
    ):
        assert root[key] == cap[key]


@pytest.mark.parametrize("known", [False, True])
def test_runtime_pair_full_classification_required_before_any_segment_read(tmp_path, known):
    bundle, resources = resources_for(tmp_path)
    suffix = b" " * 40000 + b'})[e];x=({1:2})[e];y=({3:4})[e]+".c' if known else b'})[e]+".c'
    write_coquery_archive(resources, tail_contents(suffix))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["lookup_classification_complete"] is False
    assert cap["lookup_other_span_complete"] is False
    assert cap["reason"] == "lookup_scan_or_classification_incomplete"
    assert cap["pair_planned_segment_count"] == 0 and cap["pair_read_attempts"] == 0
    assert all(row["token_span_start"] is None for row in cap["pair_segments"])


@pytest.mark.parametrize("prior", [0, 14, 15, 16])
def test_runtime_pair_record_and_segment_accounting_never_hides_second_excerpt(tmp_path, prior):
    bundle, resources = resources_for(tmp_path)
    contents = pair_contents()
    if prior:
        rpc = min(prior, 14)
        contents["prior.js"] = b"'plugin/install';" * (rpc // 2) + b"'plugin/installed';" * (
            rpc - rpc // 2
        )
        if prior == 15:
            contents["prior.js"] += b"var m={fGFs(e,t,n){}};"
        elif prior == 16:
            contents["prior.js"] += b"'plugin/install';'plugin/installed';"
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert len(source["references"]) + len(source["module_observations"]) == prior
    if prior == 16:
        assert cap["reason"] == "observation_budget"
        assert cap["pair_read_attempts"] == 0 and cap["lookup_scan_performed"] is False
        assert cap["combined_records_exported"] == cap["combined_context_segments_exported"] == 16
    else:
        assert cap["combined_records_exported"] == prior + 1 <= 16
        assert cap["combined_context_segments_exported"] == prior + 2 <= 17
        assert cap["pair_read_attempts"] == cap["pair_captured_segment_count"] == 2
        assert len(source["runtime_symbol_key_getter_other_pair_observations"]) == 1


def test_runtime_pair_global_report_caps_are_256_records_but_257_segments(tmp_path):
    bundle, resources = resources_for(tmp_path)
    contents = pair_contents()
    contents["prior.js"] = (
        b"'plugin/install';" * 7 + b"'plugin/installed';" * 7 + b"var m={fGFs(e,t,n){}};"
    )
    write_coquery_archive(resources, contents, filename="00.asar")
    for i in range(1, 16):
        write_coquery_archive(
            resources,
            {"prior.js": b"'plugin/install';" * 8 + b"'plugin/installed';" * 8},
            filename=f"{i:02}.asar",
        )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")
    cap = report["runtime_symbol_key_getter_other_pair_capture"]
    assert len(report["sources"]) == 16
    assert cap["combined_records_exported"] == 256
    assert cap["combined_context_segments_exported"] == 257
    assert cap["pair_read_attempts"] == cap["pair_captured_segment_count"] == 2
    assert cap["captured_count"] == 1
    for source in report["sources"]:
        current = source["runtime_symbol_key_getter_other_pair_capture"]
        assert current["combined_records_exported"] <= 16
        assert current["combined_context_segments_exported"] <= 17


def test_runtime_pair_first_clip_does_not_fund_a_larger_second_segment(tmp_path):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, pair_contents(padding=0))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")["sources"]
    [group] = source["runtime_symbol_key_getter_other_pair_observations"]
    first, second = group["segments"]
    assert first["context_start"] == group["entry"]["offset"]
    assert first["context_bytes"] < 16384 and second["context_bytes"] == 16384
    assert source["runtime_symbol_key_getter_other_pair_capture"]["pair_read_attempts"] == 2


@pytest.mark.parametrize("sources", [2, 3])
@pytest.mark.parametrize("failed_segment", [None, 0, 1])
def test_runtime_pair_later_global_ambiguity_clears_only_new_group_and_never_reads_again(
    tmp_path, sources, failed_segment
):
    bundle, resources = resources_for(tmp_path)
    for i in range(sources):
        contents = pair_contents()
        if i == 0 and failed_segment is not None:
            body = contents["candidate.js"]
            a = body.index(b"})[e]") + (50064 if failed_segment else 0)
            contents["candidate.js"] = body[: a - 100] + b"\xff" + body[a - 99 :]
        write_coquery_archive(resources, contents, filename=f"{i}.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")
    root = report["runtime_symbol_key_getter_other_pair_capture"]
    attempts = 2 if failed_segment is None else failed_segment + 1
    decoded = 2 if failed_segment is None else failed_segment
    assert root["reason"] == "global_entry_ambiguity" and root["pair_eligible"] is False
    assert root["pair_read_attempts"] == attempts
    assert root["pair_decoded_segment_count"] == decoded
    assert root["context_bytes_read"] == attempts * 16384
    assert root["captured_count"] == root["pair_captured_segment_count"] == 0
    assert root["combined_records_exported"] == root["combined_context_segments_exported"] == 0
    for i, source in enumerate(report["sources"]):
        cap = source["runtime_symbol_key_getter_other_pair_capture"]
        assert source["runtime_symbol_key_getter_other_pair_observations"] == []
        assert cap["pair_read_attempts"] == (attempts if i == 0 else 0)
        for row in cap["pair_segments"]:
            for key in (
                "token_span_start",
                "token_span_end",
                "context_start",
                "context_end",
                "planned_context_bytes",
            ):
                assert row[key] is None
        assert cap["lookup_other_span_start"] is cap["getter_candidate_span_start"] is None
        assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0


@pytest.mark.parametrize("aliases", [2, 3])
def test_runtime_pair_logical_aliases_refuse_without_planning_or_path_selection(tmp_path, aliases):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(
        resources,
        pair_contents(),
        aliases={f"alias-{i}.js": "candidate.js" for i in range(aliases - 1)},
    )
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["reason"] == "ambiguous_entry_range"
    assert cap["physical_candidate_entries"] == 1 and cap["logical_candidate_entries"] == aliases
    assert cap["probe_performed"] is False and cap["pair_eligible"] is False
    assert cap["pair_read_attempts"] == 0
    assert all(row["token_span_start"] is None for row in cap["pair_segments"])


@pytest.mark.parametrize("guard", ["key-span", "member-span", "old-ambiguity"])
def test_runtime_pair_original_length_and_ambiguity_guards_precede_inventory(tmp_path, guard):
    bundle, resources = resources_for(tmp_path)
    contents = pair_contents()
    if guard == "key-span":
        contents["candidate.js"] += b";var m={525659:2};"
    elif guard == "member-span":
        contents["candidate.js"] += member_runtime_body()
    else:
        contents = {"candidate.js": entry_prefix_body(rpc_count=16) + contents["candidate.js"]}
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["reason"] == (
        "key_span_limit"
        if guard == "key-span"
        else "member_span_limit"
        if guard == "member-span"
        else "old_ambiguities_required"
    )
    assert cap["lookup_scan_performed"] is False and cap["pair_planned_segment_count"] == 0
    assert cap["pair_read_attempts"] == 0


@pytest.mark.parametrize("priority", ["rpc", "modules", "loader", "entry-prefix"])
def test_runtime_pair_record_exception_never_displaces_prior_observations(tmp_path, priority):
    bundle, resources = resources_for(tmp_path)
    base = (
        entry_prefix_body(rpc_count=16)
        if priority == "rpc"
        else public_loader_body(b"{}") + b"var m={P27Z(e,t,n){}};"
        if priority == "modules"
        else public_loader_body()
        if priority == "loader"
        else entry_prefix_body()
    )
    contents = pair_contents()
    if priority == "loader":
        contents = tail_contents(
            b" " * 60000 + b"})[e];" + b" " * 50000 + b"x=({1:2})[e];",
            before=base,
            map_body=b"1:2",
            after=b" " * 60000,
        )
    elif priority == "entry-prefix":
        contents["baseline.js"] = base + b" " * (60000 - len(base))
    else:
        contents["candidate.js"] = base + contents["candidate.js"]
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["reason"] == "observation_budget" and cap["budget_omitted"] is True
    assert cap["lookup_scan_performed"] is False and cap["pair_read_attempts"] == 0
    assert cap["combined_records_exported"] == cap["combined_context_segments_exported"] == 16


@pytest.mark.parametrize("stage", ["broad", "member"])
@pytest.mark.parametrize("invalid", [False, True])
def test_runtime_pair_any_spent_old_runtime_read_blocks_both_attempts(tmp_path, stage, invalid):
    bundle, resources = resources_for(tmp_path)
    body = (b"\xff" if invalid else b"") + (
        b"x.__rspack_esm_ids;" if stage == "broad" else member_runtime_body()
    )
    write_coquery_archive(resources, {"prior.js": body}, filename="0.asar")
    write_coquery_archive(resources, pair_contents(), filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")
    first, last = report["sources"]
    assert (
        first["runtime_symbol_capture" if stage == "broad" else "runtime_symbol_member_capture"][
            "context_bytes_read"
        ]
        > 0
    )
    cap = last["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["reason"] == "runtime_window_already_read"
    assert cap["probe_performed"] is False and cap["pair_read_attempts"] == 0
    assert (
        report["runtime_symbol_key_getter_other_pair_capture"]["total_runtime_context_bytes_read"]
        > 0
    )


def test_runtime_pair_separate_prefix_budget_survives_pair_global_discard(tmp_path):
    bundle, resources = resources_for(tmp_path)
    contents = pair_contents()
    prior = entry_prefix_body(rpc_count=14).replace(b"var modules={fGFs(e,t,n){}};", b"")
    contents["prefix.js"] = prior + b" " * 60000
    write_coquery_archive(resources, contents, filename="0.asar")
    write_coquery_archive(resources, pair_contents(), filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")
    first = report["sources"][0]
    assert len(first["references"]) == 14 and len(first["entry_prefix_observations"]) == 1
    assert first["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    cap = first["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["pair_read_attempts"] == 2 and cap["context_bytes_read"] == 32768
    assert cap["combined_records_exported"] == cap["combined_context_segments_exported"] == 15
    assert first["runtime_symbol_key_getter_other_pair_observations"] == []


def test_runtime_pair_partial_or_earlier_unavailable_map_never_reopens(tmp_path):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    bundle, resources = resources_for(tmp_path)
    body = pair_contents()["candidate.js"]
    contents = {f"other-{i}.js": member_runtime_body() for i in range(3)}
    contents["candidate.js"] = body
    starts = write_coquery_archive(resources, contents)
    source = _plugin_source_references(
        resources,
        resources / "app.asar",
        starts["candidate.js"] + body.index(b"})[e]") + 5,
        runtime_context_policy="pair-v1",
    )
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["probe_scan_complete"] is False and cap["lookup_scan_performed"] is False
    assert cap["pair_read_attempts"] == 0 and cap["pair_planned_segment_count"] == 0
    (resources / "app.asar").unlink()
    write_coquery_archive(
        resources, {"candidate.js": entry_prefix_body(rpc_count=16) + body}, filename="0.asar"
    )
    write_coquery_archive(
        resources, {f"other-{i}.js": member_runtime_body() for i in range(3)}, filename="1.asar"
    )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")
    assert (
        report["runtime_symbol_key_getter_other_pair_capture"]["reason"]
        == "candidate_map_unavailable"
    )
    assert report["runtime_symbol_key_getter_other_pair_capture"]["pair_read_attempts"] == 0


def test_runtime_pair_reuses_one_open_map_parse_and_excludes_other_entry_payloads(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    contents = pair_contents()
    contents["other-0.js"] += b";x=({1:2})[e];y=({3:4})[e];"
    contents["private.bin"] = b"PRIVATE_PAIR_NONJS })[e];"
    files, payload = {}, b""
    for name, body in contents.items():
        files[name] = {"offset": str(len(payload)), "size": len(body)}
        payload += body
    files["nonjs-alias.bin"] = dict(files["candidate.js"])
    files["unpacked.js"] = {"size": 1, "unpacked": True}
    files["linked.js"] = {"link": "unpacked.js"}
    raw = canonical_asar({"files": files}, payload)
    path = resources / "app.asar"
    path.write_bytes(raw)
    original_open, original_map, original_json = Path.open, codex_handoff.mmap.mmap, json.loads
    opened, mapped, parsed = [], [], []

    def observe_open(target, *args, **kwargs):
        assert target == path
        opened.append(target)
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        mapped.append(args[1])
        return original_map(*args, **kwargs)

    def observe_json(*args, **kwargs):
        parsed.append(1)
        return original_json(*args, **kwargs)

    # Forward real filesystem/mmap/parser boundaries; primary pair matching/reads stay real.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        boundary.setattr(codex_handoff.json, "loads", observe_json)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")
    assert opened == [path] and mapped == [len(raw)] and parsed == [1]
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["probe_bytes_searched"] == len(contents["candidate.js"])
    assert cap["lookup_other_count"] == 2 and cap["pair_read_attempts"] == 2
    [group] = source["runtime_symbol_key_getter_other_pair_observations"]
    assert group["entry"]["relative_path"] == "candidate.js"
    assert "PRIVATE_PAIR_NONJS" not in json.dumps(report)


@pytest.mark.parametrize("policy", [None, "key-v1", "member-v1", "getter-v1", "tail-v1", "span-v1"])
def test_runtime_pair_old_selections_have_no_group_planning_fields_or_family(tmp_path, policy):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, pair_contents())
    report = bundled_plugin_lifecycle(
        bundle, **({"runtime_context_policy": policy} if policy else {})
    )
    assert "runtime_symbol_key_getter_other_pair_capture" not in report
    [source] = report["sources"]
    assert "runtime_symbol_key_getter_other_pair_capture" not in source
    assert "runtime_symbol_key_getter_other_pair_observations" not in source
    family = (
        "runtime_symbol_key_getter_other_span"
        if policy == "span-v1"
        else "runtime_symbol_key_getter_tail"
        if policy == "tail-v1"
        else "runtime_symbol_key_getter"
        if policy == "getter-v1"
        else "runtime_symbol_key_member"
        if policy == "member-v1"
        else "runtime_symbol_key"
    )
    assert "pair_segments" not in source[family + "_capture"]


@pytest.mark.parametrize("state", ["missing", "empty", "nonasar", "unsafe", "overlap"])
def test_runtime_pair_unparsed_sources_keep_work_unperformed_and_no_payload(tmp_path, state):
    bundle, resources = resources_for(tmp_path)
    if state == "empty":
        (resources / "app.asar").write_bytes(b"")
    elif state == "nonasar":
        (resources / "app.js").write_bytes(b"PRIVATE_PAIR_NONASAR })[e];")
    elif state != "missing":
        files = {"target.js": {"offset": "0", "size": 9}}
        if state == "unsafe":
            files = {"../target.js": {"offset": "0", "size": 9}}
        else:
            files["other.js"] = {"offset": "1", "size": 8}
        (resources / "app.asar").write_bytes(canonical_asar({"files": files}, b"p.u=xxxx;"))
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")
    for cap in [report["runtime_symbol_key_getter_other_pair_capture"]] + [
        s["runtime_symbol_key_getter_other_pair_capture"] for s in report["sources"]
    ]:
        assert len(cap) == 88
        assert (
            cap["pair_read_attempts"]
            == cap["pair_decoded_segment_count"]
            == cap["pair_captured_segment_count"]
            == 0
        )
        assert len(cap["pair_segments"]) == 2
        for row in cap["pair_segments"]:
            assert row["token_span_start"] is row["context_start"] is None
            assert row["context_bytes_read"] == 0 and row["utf8_status"] == "not_attempted"


@pytest.mark.parametrize("policy", ["PAIR-v1", "pair-v2", "UNTRUSTED_PAIR_POLICY"])
def test_runtime_pair_invalid_policy_rejects_before_io_without_echo(tmp_path, monkeypatch, policy):
    bundle, _ = resources_for(tmp_path)

    def forbidden_stat(*args, **kwargs):
        raise AssertionError("Invalid policy must precede filesystem IO")

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "stat", forbidden_stat)
        with pytest.raises(ValueError, match="^Unsupported runtime context policy$"):
            bundled_plugin_lifecycle(bundle, runtime_context_policy=policy)


def test_runtime_pair_real_map_cap_does_not_plan_partial_entry_or_open_later_source(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    other = member_runtime_body()
    selected = pair_contents()["candidate.js"]
    files = {f"other-{i}.js": {"offset": str(i * len(other)), "size": len(other)} for i in range(3)}
    files["candidate.js"] = {"offset": str(3 * len(other)), "size": BYTE_LIMIT + 256}
    framed = canonical_asar({"files": files})
    path = resources / "app.asar"
    with path.open("wb") as stream:
        stream.write(framed + other * 3 + selected)
        stream.seek(BYTE_LIMIT + 1)
        stream.write(b"PRIVATE_PAIR_AFTER_MAP })[e];")
        stream.truncate(len(framed) + 3 * len(other) + BYTE_LIMIT + 256)
    later = resources / "later.asar"
    write_coquery_archive(resources, pair_contents(), filename=later.name)
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != later
        return original_open(target, *args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")
    first, unread = report["sources"]
    cap = first["runtime_symbol_key_getter_other_pair_capture"]
    assert first["bytes_scanned"] == BYTE_LIMIT
    assert cap["probe_bytes_searched"] == BYTE_LIMIT - len(framed) - 3 * len(other)
    assert cap["probe_scan_complete"] is False and cap["pair_read_attempts"] == 0
    assert unread["read_status"] == "byte_budget"
    assert "PRIVATE_PAIR_AFTER_MAP" not in json.dumps(report)


def test_runtime_pair_source_cap_does_not_open_seventeenth_candidate(tmp_path, monkeypatch):
    bundle, resources = resources_for(tmp_path)
    for i in range(16):
        write_coquery_archive(
            resources, {"public.js": b"export const __rspack_esm_ids=[1];"}, filename=f"{i:02}.asar"
        )
    later = resources / "16.asar"
    write_coquery_archive(resources, pair_contents(), filename=later.name)
    original_open = Path.open

    def bounded_open(target, *args, **kwargs):
        assert target != later
        return original_open(target, *args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")
    assert report["source_limit_reached"] is True and len(report["sources"]) == 16
    assert report["runtime_symbol_key_getter_other_pair_capture"]["pair_read_attempts"] == 0


def test_runtime_pair_information_only_order_does_not_drop_early_token(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = b"n=({1:2})[e];" + b" " * 40000 + b",525659:1"
    contents = tail_contents(b" " * 10000 + b"})[e];" + b" " * 40000, map_body=body)
    write_coquery_archive(resources, contents)
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["key_span_before_other_span"] is False
    assert cap["lookup_other_count"] == 2 and cap["lookup_other_span_bytes"] > 32768
    assert cap["lookup_candidate_span_start"] is cap["key_span_between_opener_and_lookup"] is None
    [group] = source["runtime_symbol_key_getter_other_pair_observations"]
    assert group["key_span_before_other_span"] is False
    assert group["segments"][0]["token_span_start"] < cap["key_span_start"]
    assert group["segments"][1]["token_span_start"] > cap["key_span_end"]
    assert group["all_other_tokens_covered"] is True


def test_runtime_pair_comments_and_strings_are_not_semantic_closers(tmp_path):
    bundle, resources = resources_for(tmp_path)
    suffix = (
        b" " * 60000
        + b"/* })[e]; */"
        + b" " * 50000
        + b'"})[e];"'
        + b'c=({1:2})[e]+".css",'
        + b" " * 40000
    )
    write_coquery_archive(resources, tail_contents(suffix))
    [source] = bundled_plugin_lifecycle(bundle, runtime_context_policy="pair-v1")["sources"]
    cap = source["runtime_symbol_key_getter_other_pair_capture"]
    assert cap["lookup_raw_token_match_count"] == 3
    assert cap["lookup_known_css_shape_count"] == 1 and cap["lookup_other_count"] == 2
    assert cap["lookup_classification_byte_checks"] == 9
    [group] = source["runtime_symbol_key_getter_other_pair_observations"]
    assert group["lexical_context_verified"] is group["definitions_resolved"] is False
    assert group["mapping_resolved"] is group["runtime_binding_established"] is False
    assert group["full_other_span_context_covered"] is False


def inline_map_contents(interior=b'1:"left",525659:"fresh",2:"right"', *, suffix=None):
    if suffix is None:
        suffix = b',c=({1:"style"})[e]+".css";' + b" " * 50000 + b"c=({1:1})[e]&&p.miniCssF(e);"
    body = b'p.u=e=>"assets/async/"+e+"."+({' + interior + b'})[e]+".js"' + suffix
    return coquery_contents(body + member_runtime_body())


def test_runtime_map_complete_literal_target_proof_funds_one_current_key_window(tmp_path):
    bundle, resources = resources_for(tmp_path)
    contents = inline_map_contents()
    starts = write_coquery_archive(resources, contents)
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="map-v1")
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_map_capture"]
    assert len(cap) == 107 and len(cap["inline_table_limits"]) == 9
    assert cap["inline_table_local_association_proven"] is True
    assert cap["inline_table_scan_complete"] is cap["inline_table_lexically_valid"] is True
    assert cap["inline_table_target_property_count"] == 1
    assert cap["inline_table_target_span_matches_existing"] is True
    assert cap["inline_table_properties_validated"] == 3
    assert cap["lookup_other_count"] == 2 and cap["js_shape_count"] == 1
    assert cap["lookup_other_span_within_limit"] is False
    assert cap["lookup_candidate_span_start"] is cap["key_span_between_opener_and_lookup"] is None
    assert cap["runtime_context_read_attempts"] == cap["captured_count"] == 1
    [observation] = source["runtime_symbol_key_getter_map_observations"]
    assert '525659:"fresh"' in observation["context"]
    assert observation["inline_table_local_association_proven"] is True
    assert observation["target_value_in_context"] is observation["key_span_in_context"] is True
    assert observation["entry"]["offset"] == starts["candidate.js"]
    assert observation["context_bytes"] <= 32768
    assert cap["inline_table_bytes_loaded"] == cap["inline_table_span_bytes"]
    assert cap["inline_table_byte_checks"] <= 64 * (cap["inline_table_bytes_loaded"] + 1)
    assert cap["js_shape_byte_checks"] <= 6 * cap["lookup_raw_token_match_count"]
    assert cap["context_bytes_read"] == cap["total_runtime_context_bytes_read"]
    assert report["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0
    for field in (
        "lexical_context_verified",
        "runtime_binding_established",
        "mapping_resolved",
        "definitions_resolved",
    ):
        assert observation[field] is cap[field] is False


def run_inline_map(
    tmp_path, interior=b'1:"left",525659:"fresh",2:"right"', *, contents=None, aliases=None
):
    bundle, resources = resources_for(tmp_path)
    contents = inline_map_contents(interior) if contents is None else contents
    starts = write_coquery_archive(resources, contents, aliases=aliases)
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="map-v1")
    return report, report["sources"][0]["runtime_symbol_key_getter_map_capture"], starts


@pytest.mark.parametrize("key", [b"525659", b'"525659"', b"'525659'"])
@pytest.mark.parametrize("quote", [b'"', b"'"])
def test_runtime_map_real_plain_string_keys_and_values_keep_exact_raw_spans(tmp_path, key, quote):
    interior = b'0:"",' + key + b" : " + quote + b"current-value" + quote + b","
    report, cap, starts = run_inline_map(tmp_path, interior)
    assert cap["inline_table_local_association_proven"] is True
    assert cap["inline_table_properties_validated"] == 2
    assert cap["inline_table_target_key_span_end"] - cap[
        "inline_table_target_key_span_start"
    ] == len(key)
    assert cap["inline_table_target_key_span_start"] == starts[
        "candidate.js"
    ] + 31 + interior.index(key)
    [obs] = report["sources"][0]["runtime_symbol_key_getter_map_observations"]
    context = obs["context"].encode()
    a = obs["inline_table_target_value_span_start"] - obs["context_start"]
    z = obs["inline_table_target_value_span_end"] - obs["context_start"]
    assert context[a:z] == quote + b"current-value" + quote
    assert "value" not in obs and cap["inline_table_target_property_count"] == 1


@pytest.mark.parametrize(
    "alias",
    [
        b"5.25659e5",
        b"525659e0",
        b"5256590e-1",
        b"0.525659e6",
        b"525659.0",
        b'"525659"',
        b"'525659'",
        b"525659",
    ],
)
@pytest.mark.parametrize("before", [False, True])
def test_runtime_map_semantic_target_aliases_refuse_complete_table_without_last_wins(
    tmp_path, alias, before
):
    items = [b'525659:"first"', alias + b':"second"']
    if before:
        items.reverse()
    report, cap, _ = run_inline_map(tmp_path, b",".join(items))
    assert cap["inline_table_scan_complete"] is cap["inline_table_lexically_valid"] is True
    assert cap["inline_table_target_property_count"] == 2
    assert cap["inline_table_local_association_proven"] is False
    assert cap["reason"] == "inline_map_target_ambiguous"
    assert cap["inline_table_target_key_span_start"] is None
    assert cap["inline_table_target_value_span_start"] is None
    assert cap["context_bytes_read"] == cap["runtime_context_read_attempts"] == 0
    assert report["sources"][0]["runtime_symbol_key_getter_map_observations"] == []


@pytest.mark.parametrize(
    "key",
    [
        b'"0525659"',
        b'"525659.0"',
        b'"5.25659e5"',
        b'"525659e0"',
        b'"+525659"',
        b'"-0"',
        b'""',
        b'"a b"',
        b"0",
        b"0.0e+32",
        b"1e2",
        b"10e-1",
        b"9007199254740991",
        b"90071992547409910e-1",
    ],
)
def test_runtime_map_exact_safe_numbers_and_quoted_lookalikes_do_not_alias_target(tmp_path, key):
    _, cap, _ = run_inline_map(tmp_path, key + b':"other",525659:"fresh"')
    assert cap["inline_table_local_association_proven"] is True
    assert (
        cap["inline_table_target_property_count"] == 1
        and cap["inline_table_properties_validated"] == 2
    )
    assert cap["inline_table_bytes_loaded"] == cap["inline_table_span_bytes"]


@pytest.mark.parametrize(
    "key",
    [
        b"525658.9999999999999999999",
        b"525659.0000000000000000001",
        b"1.5",
        b"1e-1",
        b"9007199254740992",
        b"99999999999999999999999999999999",
        b"0x8055b",
        b"0b101",
        b"0o123",
        b"525659n",
        b"525_659",
        b"0525659",
        b"-525659",
        b"+525659",
        b".525659e6",
        b"525659.",
        b"525659e",
        b"525659e+",
        b"0e000",
        b"0e33",
        b"0e-33",
        b"0e12345678901234567890",
        b"NaN",
        b"Infinity",
        b"1" * 33,
        b"1.0000000000000000000000000000000",
    ],
)
def test_runtime_map_unsupported_or_precision_sensitive_numeric_key_refuses_entire_proof(
    tmp_path, key
):
    report, cap, _ = run_inline_map(tmp_path, b'525659:"fresh",' + key + b':"unsupported"')
    assert cap["inline_table_scan_performed"] is True
    assert cap["inline_table_scan_complete"] is cap["inline_table_lexically_valid"] is False
    assert cap["inline_table_local_association_proven"] is False
    assert cap["inline_table_target_property_count"] is None
    assert cap["inline_table_target_value_span_start"] is None
    assert cap["inline_table_failure_offset"] is not None
    assert cap["context_bytes_read"] == cap["runtime_context_read_attempts"] == 0
    assert report["sources"][0]["runtime_symbol_key_getter_map_observations"] == []


@pytest.mark.parametrize(
    "tail",
    [
        b'/* ignored? */1:"x"',
        b'// comment\n1:"x"',
        b'1:{525659:"nested"}',
        b'1:["x"]',
        b"1:call()",
        b"1:1",
        b"1:true",
        b"1:null",
        b"1:`text`",
        b"...other",
        b'[1]:"x"',
        b"method(){}",
        b"get value(){}",
        b'bare:"x"',
        b'"__proto__":"x"',
        b"'__proto__':'x'",
        b'"escaped\\u0031":"x"',
        b'1:"escaped\\n"',
        b'1:"control\x01"',
        b'1:"nonascii\xc3\xa9"',
        b'1:"missing',
        b"1:",
        b'};x={1:"x"',
        b",",
        b'1:"x";2:"y"',
        b'1:"x"2:"y"',
    ],
)
def test_runtime_map_unsupported_table_syntax_cannot_leave_partial_target_proof(tmp_path, tail):
    _, cap, _ = run_inline_map(tmp_path, b'525659:"fresh",' + tail)
    assert cap["inline_table_scan_performed"] is True
    assert cap["inline_table_local_association_proven"] is False
    assert cap["inline_table_target_property_count"] is None
    assert cap["inline_table_target_key_span_start"] is None
    assert cap["inline_table_scan_complete"] is False and cap["context_bytes_read"] == 0


@pytest.mark.parametrize(
    "value",
    [
        b"525659:'lookalike'",
        b'{525659:"lookalike"}',
        b"/* 525659:value */",
        b"__proto__",
        b"{}:,[]()",
        b"",
        b"\\",
    ],
)
def test_runtime_map_value_content_is_consumed_without_property_search(tmp_path, value):
    if b'"' in value:
        literal = b"'" + value + b"'"
    else:
        literal = b'"' + value + b'"'
    _, cap, _ = run_inline_map(tmp_path, b"1:" + literal + b',525659:"fresh"')
    if value == b"\\":
        assert cap["inline_table_local_association_proven"] is False
    elif b"{525659:" in value:
        assert cap["inline_table_target_property_count"] == 1
        assert cap["inline_table_target_span_matches_existing"] is False
        assert cap["reason"] == "inline_map_target_span_mismatch"
        assert cap["context_bytes_read"] == 0
    else:
        assert cap["inline_table_local_association_proven"] is True


@pytest.mark.parametrize("kind,limit", [("key", 64), ("value", 128), ("whitespace", 64)])
@pytest.mark.parametrize("extra", [0, 1])
def test_runtime_map_scalar_limits_apply_before_any_unbounded_work(tmp_path, kind, limit, extra):
    count = limit + extra
    if kind == "key":
        interior = b'"' + b"k" * count + b'":"v",525659:"fresh"'
    elif kind == "value":
        interior = b'1:"' + b"v" * count + b'",525659:"fresh"'
    else:
        interior = b" " * count + b'525659:"fresh"' + b" " * count
    _, cap, _ = run_inline_map(tmp_path, interior)
    assert cap["inline_table_local_association_proven"] is (extra == 0)
    assert cap["inline_table_byte_checks"] <= 64 * (cap["inline_table_bytes_loaded"] + 1)
    if extra:
        assert cap["inline_table_bytes_loaded"] <= len(interior)
        assert cap["context_bytes_read"] == 0


@pytest.mark.parametrize("size", [262144, 262145])
def test_runtime_map_entire_table_new_cpu_budget_is_separate_from_context_budget(tmp_path, size):
    first = b'525659:"fresh"'
    n, remaining = divmod(size - len(first), 5)
    interior = first + b',1:""' * n + b" " * remaining
    assert len(interior) == size
    _, cap, _ = run_inline_map(tmp_path, interior)
    assert cap["inline_table_span_bytes"] == size
    if size == 262144:
        assert cap["inline_table_local_association_proven"] is True
        assert cap["inline_table_bytes_loaded"] == size
        assert cap["inline_table_properties_validated"] == n + 1
        assert cap["context_bytes_read"] <= 32768
        assert cap["inline_table_byte_checks"] <= 64 * (size + 1)
    else:
        assert cap["reason"] == "inline_map_span_limit"
        assert cap["inline_table_scan_performed"] is False
        assert cap["inline_table_bytes_loaded"] == cap["context_bytes_read"] == 0


@pytest.mark.parametrize(
    "suffix,reason,count",
    [
        (b";", "captured_unresolved", 1),
        (b";c=({1:1})[e]&&p.miniCssF(e);", "captured_unresolved", 1),
        (b';/* })[e]+".js" */', "js_shape_ambiguous", 2),
        (b";'})[e]+\".js\"';", "js_shape_ambiguous", 2),
    ],
)
def test_runtime_map_counts_complete_js_subset_before_any_context_or_lexer(
    tmp_path, suffix, reason, count
):
    _, cap, _ = run_inline_map(tmp_path, contents=inline_map_contents(suffix=suffix))
    assert cap["js_shape_count"] == count and cap["js_shape_inventory_complete"] is True
    assert cap["reason"] == reason
    if count > 1:
        assert cap["js_shape_span_start"] is cap["inline_table_span_start"] is None
        assert cap["inline_table_scan_performed"] is False and cap["context_bytes_read"] == 0


@pytest.mark.parametrize("continuation", [b'+".css"', b"+'.js'", b' +".js"', b'+".JS"', b"+ext"])
def test_runtime_map_js_continuation_subset_is_exact_and_scoped(tmp_path, continuation):
    contents = inline_map_contents()
    contents["candidate.js"] = contents["candidate.js"].replace(
        b'})[e]+".js"', b"})[e]" + continuation, 1
    )
    _, cap, _ = run_inline_map(tmp_path, contents=contents)
    assert cap["js_shape_count"] == 0 and cap["js_shape_inventory_complete"] is True
    assert cap["reason"] == "js_shape_absent_in_selected_suffix"
    assert cap["inline_table_scan_performed"] is False and cap["context_bytes_read"] == 0


def test_runtime_map_unique_early_shape_is_not_filtered_away_by_key_order(tmp_path):
    body = b'p.u=e=>"assets/async/"+e+"."+({1:"x"})[e]+".js";other={525659:"elsewhere"};'
    _, cap, _ = run_inline_map(tmp_path, contents=coquery_contents(body + member_runtime_body()))
    assert cap["js_shape_count"] == 1
    assert cap["reason"] == "inline_map_key_outside_bounds"
    assert cap["inline_table_scan_performed"] is False and cap["context_bytes_read"] == 0


def test_runtime_map_anchored_text_inside_outer_comment_is_only_local_proof(tmp_path):
    contents = inline_map_contents()
    contents["candidate.js"] = b"/*" + contents["candidate.js"] + b"*/"
    report, cap, _ = run_inline_map(tmp_path, contents=contents)
    assert cap["inline_table_local_association_proven"] is True
    assert cap["lexical_context_verified"] is cap["runtime_binding_established"] is False
    assert report["status"] == "unresolved" and report["definitions_resolved"] is False


@pytest.mark.parametrize("prior", [14, 15, 16])
def test_runtime_map_single_context_keeps_strict_physical_record_caps(tmp_path, prior):
    contents = inline_map_contents()
    contents["prior.js"] = b"'plugin/install';" * 7 + b"'plugin/installed';" * 7
    if prior >= 15:
        contents["prior.js"] += b"var m={fGFs(e,t,n){}};"
    if prior == 16:
        contents["prior.js"] += b"'plugin/install';'plugin/installed';"
    report, cap, _ = run_inline_map(tmp_path, contents=contents)
    [source] = report["sources"]
    assert cap["record_budget_policy"] == "strict_single_context_v1"
    assert (
        cap["combined_record_limit_per_source"]
        == cap["combined_context_segment_limit_per_source"]
        == 16
    )
    assert (
        cap["combined_records_exported"]
        == cap["combined_context_segments_exported"]
        == min(16, prior + 1)
    )
    assert cap["captured_count"] == cap["runtime_context_read_attempts"] == int(prior < 16)
    assert len(source["references"]) + len(source["module_observations"]) == prior
    if prior == 16:
        assert cap["reason"] == "observation_budget"
        assert cap["probe_performed"] is cap["inline_table_scan_performed"] is False
    else:
        assert len(source["runtime_symbol_key_getter_map_observations"]) == 1


@pytest.mark.parametrize("invalid", ["byte", "end_boundary", "prefix"])
def test_runtime_map_strict_utf8_one_attempt_retains_local_proof_without_retry(tmp_path, invalid):
    contents = inline_map_contents()
    body = contents["candidate.js"]
    if invalid == "prefix":
        body = b"\xff" + body
    else:
        key = body.index(b"525659")
        point = 1000 if invalid == "byte" else key + 6 + 16381 - 1
        bad = b"\xff" if invalid == "byte" else b"\xc3\xa9"
        body = body[:point] + bad + body[point + len(bad) :]
    contents["candidate.js"] = body
    report, cap, _ = run_inline_map(tmp_path, contents=contents)
    assert cap["inline_table_scan_complete"] is cap["inline_table_local_association_proven"] is True
    assert cap["reason"] == "context_utf8_unavailable"
    assert cap["runtime_context_read_attempts"] == 1 and 0 < cap["context_bytes_read"] <= 32768
    assert cap["captured_count"] == 0
    assert report["sources"][0]["runtime_symbol_key_getter_map_observations"] == []


@pytest.mark.parametrize("aliases", [1, 2, 3])
def test_runtime_map_logical_aliases_refuse_before_any_new_query_or_lexer(tmp_path, aliases):
    report, cap, _ = run_inline_map(
        tmp_path, aliases={f"alias-{i}.js": "candidate.js" for i in range(aliases)}
    )
    assert (
        cap["physical_candidate_entries"] == 1 and cap["logical_candidate_entries"] == aliases + 1
    )
    assert cap["reason"] == "ambiguous_entry_range"
    assert cap["probe_performed"] is cap["inline_table_scan_performed"] is False
    assert cap["js_shape_classification_performed"] is False and cap["js_shape_count"] is None
    assert cap["inline_table_bytes_loaded"] == cap["context_bytes_read"] == 0
    assert report["sources"][0]["runtime_symbol_key_getter_map_observations"] == []


@pytest.mark.parametrize("invalid", [False, True])
def test_runtime_map_global_ambiguity_discards_only_new_context_provenance_and_keeps_spent_work(
    tmp_path, invalid
):
    bundle, resources = resources_for(tmp_path)
    contents = inline_map_contents()
    if invalid:
        contents["candidate.js"] = b"\xff" + contents["candidate.js"]
    contents["prior.js"] = b"'plugin/install';'plugin/installed';var m={fGFs(e,t,n){}};"
    for i in range(3):
        write_coquery_archive(resources, contents, filename=f"{i}.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="map-v1")
    cap = report["runtime_symbol_key_getter_map_capture"]
    assert cap["reason"] == "global_entry_ambiguity" and cap["ambiguous"] is True
    assert cap["runtime_context_read_attempts"] == 1 and cap["context_bytes_read"] > 0
    assert (
        cap["inline_table_bytes_loaded"] > 0
        and cap["inline_table_local_association_proven"] is False
    )
    assert cap["inline_table_target_property_count"] is None
    for source in report["sources"]:
        local = source["runtime_symbol_key_getter_map_capture"]
        assert source["runtime_symbol_key_getter_map_observations"] == []
        assert local["js_shape_span_start"] is local["inline_table_target_value_span_end"] is None
        assert local["inline_table_local_association_proven"] is False
        assert len(source["references"]) == 2 and len(source["module_observations"]) == 1
        assert (
            local["combined_records_exported"] == local["combined_context_segments_exported"] == 3
        )
    assert (
        report["sources"][1]["runtime_symbol_key_getter_map_capture"]["inline_table_bytes_loaded"]
        == 0
    )
    assert (
        report["sources"][2]["runtime_symbol_key_getter_map_capture"][
            "runtime_context_read_attempts"
        ]
        == 0
    )


@pytest.mark.parametrize("stage", ["broad", "member"])
@pytest.mark.parametrize("invalid", [False, True])
def test_runtime_map_any_actual_old_read_blocks_new_subset_lexer_and_context(
    tmp_path, stage, invalid
):
    bundle, resources = resources_for(tmp_path)
    prior = (b"\xff" if invalid else b"") + (
        b"x.__rspack_esm_ids;" if stage == "broad" else member_runtime_body()
    )
    write_coquery_archive(resources, {"prior.js": prior}, filename="0.asar")
    write_coquery_archive(resources, inline_map_contents(), filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="map-v1")
    cap = report["sources"][1]["runtime_symbol_key_getter_map_capture"]
    assert cap["reason"] == "runtime_window_already_read"
    assert (
        cap["probe_performed"]
        is cap["js_shape_classification_performed"]
        is cap["inline_table_scan_performed"]
        is False
    )
    assert cap["context_bytes_read"] == cap["runtime_context_read_attempts"] == 0
    assert report["runtime_symbol_key_getter_map_capture"]["total_runtime_context_bytes_read"] > 0


def test_runtime_map_entry_prefix_budget_remains_separate_after_new_global_discard(tmp_path):
    bundle, resources = resources_for(tmp_path)
    contents = inline_map_contents()
    contents["prefix.js"] = (
        entry_prefix_body(rpc_count=14).replace(b"var modules={fGFs(e,t,n){}};", b"") + b" " * 60000
    )
    write_coquery_archive(resources, contents, filename="0.asar")
    write_coquery_archive(resources, inline_map_contents(), filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="map-v1")
    first = report["sources"][0]
    assert first["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert len(first["entry_prefix_observations"]) == 1
    cap = first["runtime_symbol_key_getter_map_capture"]
    assert cap["runtime_context_read_attempts"] == 1
    assert 0 < cap["context_bytes_read"] <= 32768
    assert cap["combined_records_exported"] == cap["combined_context_segments_exported"] == 15
    assert first["runtime_symbol_key_getter_map_observations"] == []


def test_runtime_map_partial_and_earlier_unavailable_map_never_reopens(tmp_path):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    bundle, resources = resources_for(tmp_path)
    body = inline_map_contents()["candidate.js"]
    contents = {f"other-{i}.js": member_runtime_body() for i in range(3)}
    contents["candidate.js"] = body
    starts = write_coquery_archive(resources, contents)
    source = _plugin_source_references(
        resources,
        resources / "app.asar",
        starts["candidate.js"] + body.index(b"})[e]") + 11,
        runtime_context_policy="map-v1",
    )
    cap = source["runtime_symbol_key_getter_map_capture"]
    assert cap["probe_scan_complete"] is False
    assert cap["js_shape_count"] is None and cap["inline_table_scan_performed"] is False
    assert cap["context_bytes_read"] == 0
    (resources / "app.asar").unlink()
    write_coquery_archive(
        resources, {"candidate.js": entry_prefix_body(rpc_count=16) + body}, filename="0.asar"
    )
    write_coquery_archive(
        resources, {f"other-{i}.js": member_runtime_body() for i in range(3)}, filename="1.asar"
    )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="map-v1")
    assert report["runtime_symbol_key_getter_map_capture"]["reason"] == "candidate_map_unavailable"
    assert report["runtime_symbol_key_getter_map_capture"]["inline_table_bytes_loaded"] == 0


def test_runtime_map_one_real_open_map_and_asar_parse_exclude_other_payloads(tmp_path, monkeypatch):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    contents = inline_map_contents()
    contents["other-0.js"] += b';p.u=e=>"not-selected";})[e]+".js";'
    contents["private.bin"] = b'PRIVATE_MAP_PAYLOAD p.u=({525659:"private"})[e]+".js"'
    files, payload = {}, b""
    for name, body in contents.items():
        files[name] = {"offset": str(len(payload)), "size": len(body)}
        payload += body
    files["nonjs-alias.bin"] = dict(files["candidate.js"])
    files["unpacked.js"] = {"size": 1, "unpacked": True}
    files["linked.js"] = {"link": "unpacked.js"}
    raw = canonical_asar({"files": files}, payload)
    path = resources / "app.asar"
    path.write_bytes(raw)
    original_open, original_map, original_json = Path.open, codex_handoff.mmap.mmap, json.loads
    calls = []

    def observe_open(target, *args, **kwargs):
        assert target == path
        calls.append("open")
        return original_open(target, *args, **kwargs)

    def observe_map(*args, **kwargs):
        calls.append("map")
        return original_map(*args, **kwargs)

    def observe_json(*args, **kwargs):
        calls.append("parse")
        return original_json(*args, **kwargs)

    # Forward real IO/parser boundaries; the new lexical subject and reads remain real.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        boundary.setattr(codex_handoff.json, "loads", observe_json)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="map-v1")
    assert calls == ["open", "map", "parse"]
    cap = report["runtime_symbol_key_getter_map_capture"]
    assert cap["inline_table_local_association_proven"] is True
    assert cap["probe_bytes_searched"] == len(contents["candidate.js"])
    assert "PRIVATE_MAP_PAYLOAD" not in json.dumps(report)


@pytest.mark.parametrize(
    "policy", [None, "key-v1", "member-v1", "getter-v1", "tail-v1", "span-v1", "pair-v1"]
)
def test_runtime_map_existing_selections_have_no_new_family_or_lexer_fields(tmp_path, policy):
    bundle, resources = resources_for(tmp_path)
    write_coquery_archive(resources, inline_map_contents())
    report = bundled_plugin_lifecycle(
        bundle, **({"runtime_context_policy": policy} if policy else {})
    )
    assert "runtime_symbol_key_getter_map_capture" not in report
    source = report["sources"][0]
    assert "runtime_symbol_key_getter_map_capture" not in source
    assert "runtime_symbol_key_getter_map_observations" not in source
    assert "inline_table_bytes_loaded" not in json.dumps(report)


@pytest.mark.parametrize("state", ["missing", "empty", "nonasar", "unsafe", "overlap"])
def test_runtime_map_unvalidated_sources_leave_new_grammar_and_work_unknown(tmp_path, state):
    bundle, resources = resources_for(tmp_path)
    if state == "empty":
        (resources / "app.asar").write_bytes(b"")
    elif state == "nonasar":
        (resources / "public.js").write_bytes(b"PRIVATE_MAP_STANDALONE")
    elif state != "missing":
        files = {"candidate.js": {"offset": "0", "size": 9}}
        if state == "unsafe":
            files = {"../candidate.js": {"offset": "0", "size": 9}}
        else:
            files["partial.js"] = {"offset": "1", "size": 8}
        (resources / "app.asar").write_bytes(canonical_asar({"files": files}, b"p.u=xxxx;"))
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="map-v1")
    cap = report["runtime_symbol_key_getter_map_capture"]
    assert len(cap) == 107
    assert cap["inline_table_scan_complete"] is cap["inline_table_target_property_count"] is None
    assert cap["js_shape_count"] is None and cap["inline_table_scan_performed"] is False
    assert cap["inline_table_bytes_loaded"] == cap["runtime_context_read_attempts"] == 0
    assert "PRIVATE_MAP_STANDALONE" not in json.dumps(report)


@pytest.mark.parametrize("policy", ["MAP-v1", "map-v2", "UNTRUSTED_MAP_POLICY"])
def test_runtime_map_invalid_policy_rejects_before_io_without_echo(tmp_path, monkeypatch, policy):
    bundle, _ = resources_for(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("Unsupported policy must fail before IO")

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "stat", forbidden)
        with pytest.raises(ValueError, match="^Unsupported runtime context policy$"):
            bundled_plugin_lifecycle(bundle, runtime_context_policy=policy)


@pytest.mark.parametrize("number", [b"0." + b"0" * 30, b"0e+32", b"0e-32", b"0e+00"])
def test_runtime_map_bounded_exact_zero_numeric_endpoints_remain_supported(tmp_path, number):
    _, cap, _ = run_inline_map(tmp_path, number + b':"other",525659:"fresh"')
    assert cap["inline_table_local_association_proven"] is True
    assert cap["inline_table_numeric_keys_validated"] == 2
    assert cap["inline_table_byte_checks"] <= 64 * (cap["inline_table_bytes_loaded"] + 1)


def test_runtime_map_target_looking_value_alone_is_not_a_target_property(tmp_path):
    _, cap, _ = run_inline_map(tmp_path, b'1:"{525659:fake}"')
    assert cap["inline_table_scan_complete"] is cap["inline_table_lexically_valid"] is True
    assert cap["inline_table_target_property_count"] == 0
    assert cap["reason"] == "inline_map_target_absent"
    assert cap["runtime_context_read_attempts"] == 0


@pytest.mark.parametrize(
    "tail,reason,unknown",
    [
        (b'})[e]+".j', "js_shape_scan_or_classification_incomplete", 1),
        (b"", "js_shape_absent_in_selected_suffix", 0),
    ],
)
def test_runtime_map_complete_entry_with_missing_or_truncated_js_shape_does_not_parse(
    tmp_path, tail, reason, unknown
):
    body = member_runtime_body() + b';p.u=e=>"assets/async/"+e+"."+({525659:"fresh"' + tail
    _, cap, _ = run_inline_map(tmp_path, contents=coquery_contents(body))
    assert cap["probe_scan_complete"] is cap["lookup_scan_complete"] is True
    assert cap["js_shape_classification_performed"] is True
    assert cap["js_shape_count"] == 0 and cap["js_shape_unclassified_count"] == unknown
    assert cap["reason"] == reason
    assert cap["inline_table_scan_performed"] is False and cap["context_bytes_read"] == 0


def test_runtime_map_utf8_offsets_stay_bytes_and_context_contains_whole_current_value(tmp_path):
    contents = inline_map_contents()
    contents["candidate.js"] = "// π😀\n".encode() + contents["candidate.js"]
    report, cap, starts = run_inline_map(tmp_path, contents=contents)
    [obs] = report["sources"][0]["runtime_symbol_key_getter_map_observations"]
    expected = starts["candidate.js"] + contents["candidate.js"].index(b"525659")
    assert cap["key_span_start"] == cap["inline_table_target_key_span_start"] == expected
    assert obs["context"].encode() == contents["candidate.js"][: obs["context_bytes"]]
    assert obs["target_value_in_context"] is obs["context_utf8_lossless"] is True


def test_runtime_map_global_report_limit_returns_to_256_physical_contexts(tmp_path):
    bundle, resources = resources_for(tmp_path)
    contents = inline_map_contents()
    contents["prior.js"] = (
        b"'plugin/install';" * 7 + b"'plugin/installed';" * 7 + b"var m={fGFs(e,t,n){}};"
    )
    write_coquery_archive(resources, contents, filename="00.asar")
    for i in range(1, 16):
        write_coquery_archive(
            resources,
            {"public.js": b"'plugin/install';" * 8 + b"'plugin/installed';" * 8},
            filename=f"{i:02}.asar",
        )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="map-v1")
    cap = report["runtime_symbol_key_getter_map_capture"]
    assert len(report["sources"]) == 16 and cap["captured_count"] == 1
    assert cap["combined_records_exported"] == cap["combined_context_segments_exported"] == 256
    assert cap["runtime_context_read_attempts"] == 1
    for source in report["sources"]:
        local = source["runtime_symbol_key_getter_map_capture"]
        assert (
            local["combined_records_exported"] == local["combined_context_segments_exported"] == 16
        )


def test_runtime_map_actual_shared_prefix_cap_and_source_cap_do_not_open_unavailable_sources(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    other = member_runtime_body()
    body = inline_map_contents()["candidate.js"]
    files = {f"other-{i}.js": {"offset": str(i * len(other)), "size": len(other)} for i in range(3)}
    files["candidate.js"] = {"offset": str(3 * len(other)), "size": BYTE_LIMIT + 256}
    framed = canonical_asar({"files": files})
    path = resources / "00.asar"
    with path.open("wb") as stream:
        stream.write(framed + other * 3 + body)
        stream.seek(BYTE_LIMIT + 1)
        stream.write(b"PRIVATE_MAP_BEYOND_PREFIX")
        stream.truncate(len(framed) + 3 * len(other) + BYTE_LIMIT + 256)
    for i in range(1, 17):
        write_coquery_archive(resources, inline_map_contents(), filename=f"{i:02}.asar")
    original = Path.open
    opened = []

    def bounded_open(target, *args, **kwargs):
        assert target == path
        opened.append(target)
        return original(target, *args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded_open)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="map-v1")
    assert opened == [path] and len(report["sources"]) == 16
    assert report["source_limit_reached"] is True
    assert report["sources"][0]["bytes_scanned"] == BYTE_LIMIT
    assert report["sources"][1]["read_status"] == "byte_budget"
    cap = report["runtime_symbol_key_getter_map_capture"]
    assert cap["probe_scan_complete"] is False
    assert cap["inline_table_scan_performed"] is False and cap["context_bytes_read"] == 0
    assert "PRIVATE_MAP_BEYOND_PREFIX" not in json.dumps(report)


def write_file_archive(resources, contents, *, aliases=None, filename="app.asar", extra=None):
    files, offsets, payload = {}, {}, bytearray()

    def put(path, record):
        node = files
        parts = path.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part, {"files": {}})["files"]
        node[parts[-1]] = record

    records = {}
    for name, body in contents.items():
        offsets[name] = len(payload)
        records[name] = {"offset": str(len(payload)), "size": len(body)}
        put(name, records[name])
        payload.extend(body)
    for name, target in (aliases or {}).items():
        put(name, dict(records[target]))
    for name, record in (extra or {}).items():
        put(name, record)
    raw = canonical_asar({"files": files}, bytes(payload))
    (resources / filename).write_bytes(raw)
    origin = len(raw) - len(payload)
    return {name: origin + offset for name, offset in offsets.items()}


def file_contents(
    value=b"a1b2",
    *,
    owner="ui/assets/owner.js",
    target_body=b"export const syntheticCandidate=1;",
    include_target=True,
):
    contents = inline_map_contents(b'1:"other",525659:"' + value + b'",2:"last"')
    contents[owner] = contents.pop("candidate.js")
    base = owner[: owner.rfind("/", 0, owner.rfind("/")) + 1]
    target = (
        base + "assets/async/525659." + value.decode("ascii") + ".js" if value.isascii() else None
    )
    if include_target:
        contents[target] = target_body
    return contents, target


def test_runtime_file_fresh_conditional_candidate_prefix_uses_one_funded_read(tmp_path):
    bundle, resources = resources_for(tmp_path)
    contents, target = file_contents()
    starts = write_file_archive(resources, contents)
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="file-v1")
    [source] = report["sources"]
    cap = source["runtime_symbol_key_getter_file_capture"]
    assert len(cap) == 155 and len(cap["candidate_limits"]) == 11
    assert cap["inline_table_local_association_proven"] is True
    assert cap["candidate_path_constructed"] is True
    assert cap["candidate_value_valid"] is True and cap["candidate_value_source_bytes_loaded"] == 4
    assert cap["candidate_value_byte_checks"] == 16
    assert cap["candidate_entry"]["relative_path"] == target
    assert cap["table_owner_entry"]["relative_path"] == "ui/assets/owner.js"
    assert cap["candidate_logical_owner_count"] == cap["candidate_physical_match_count"] == 1
    j, p = len(contents), len(target)
    assert cap["candidate_metadata_prospective_work_units"] == j * (p + 2)
    assert cap["candidate_metadata_work_reserved_units"] == j * (p + 2)
    assert cap["candidate_index_entries_seen"] == cap["candidate_owner_entries_seen"] == j
    assert cap["candidate_path_comparisons"] == j and cap["candidate_range_comparisons"] == 2 * j
    assert cap["candidate_metadata_work_remaining_units"] == 8388608 - j * (p + 2)
    assert cap["runtime_context_read_attempts"] == cap["captured_count"] == 1
    [obs] = source["runtime_symbol_key_getter_file_observations"]
    assert len(obs) == 60 and "entry" not in obs
    assert obs["context"] == contents[target].decode()
    assert obs["context_start"] == starts[target]
    assert obs["context_truncated"] is False and obs["candidate_full_range_mapped"] is True
    assert obs["key_span_in_context"] is obs["target_value_in_context"] is False
    assert obs["context_entry_role"] == "candidate_entry"
    assert obs["provenance_entry_role"] == "table_owner_entry"
    assert obs["candidate_import_site_reverified"] is False
    for field in (
        "lexical_context_verified",
        "runtime_binding_established",
        "mapping_resolved",
        "definitions_resolved",
    ):
        assert obs[field] is cap[field] is False


def run_file_report(
    tmp_path,
    *,
    value=b"a1b2",
    owner="ui/assets/owner.js",
    target_body=b"// synthetic candidate",
    include_target=True,
    aliases=None,
    extra=None,
    contents=None,
):
    bundle, resources = resources_for(tmp_path)
    generated, target = file_contents(
        value, owner=owner, target_body=target_body, include_target=include_target
    )
    contents = generated if contents is None else contents
    starts = write_file_archive(resources, contents, aliases=aliases, extra=extra)
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="file-v1")
    return report, report["sources"][0]["runtime_symbol_key_getter_file_capture"], target, starts


@pytest.mark.parametrize("value", [b"0", b"dead", b"0123456789abcdef", b"f" * 128])
def test_runtime_file_rederives_fresh_supported_values_without_stale_value_or_length_guess(
    tmp_path, value
):
    report, cap, target, _ = run_file_report(tmp_path, value=value)
    assert cap["candidate_entry"]["relative_path"] == target
    assert cap["candidate_value_source_bytes_loaded"] == len(value)
    assert cap["candidate_value_byte_checks"] == 4 * len(value)
    [obs] = report["sources"][0]["runtime_symbol_key_getter_file_observations"]
    assert (
        "value" not in obs
        and obs["candidate_association_status"] == "lexically_conditional_unresolved"
    )
    assert cap["candidate_string_work_upper_bound"] > cap["candidate_value_source_bytes_loaded"]


@pytest.mark.parametrize(
    "value",
    [
        b"",
        b"ABCD",
        b"A",
        b"nothex",
        b"a.b",
        b"../a",
        b"a/b",
        b"a:b",
        b"a%b",
        b"a?b",
        b"a#b",
        b"a b",
        b"a-b",
        b"a_b",
        b"a;b",
        b"a@b",
    ],
)
def test_runtime_file_unsupported_safe_value_subset_refuses_before_path_or_metadata_work(
    tmp_path, value
):
    report, cap, _, _ = run_file_report(tmp_path, value=value, include_target=False)
    assert cap["inline_table_local_association_proven"] is True
    assert cap["candidate_value_valid"] is False
    assert cap["candidate_failure_kind"] == (
        "candidate_value_length" if not value else "candidate_value_unsupported"
    )
    assert cap["candidate_path_constructed"] is False
    assert cap["candidate_metadata_preflight_performed"] is False
    assert cap["candidate_metadata_prospective_work_units"] is None
    assert (
        cap["candidate_index_entries_seen"]
        == cap["candidate_range_comparisons"]
        == cap["context_bytes_read"]
        == 0
    )
    assert cap["candidate_entry"] is cap["table_owner_entry"] is None
    assert report["sources"][0]["runtime_symbol_key_getter_file_observations"] == []


@pytest.mark.parametrize("value", [b"x" * 129, b"a\\b", b"a\x01b", b"\xc3\xa9", b"a\nb"])
def test_runtime_file_unsupported_table_value_fails_existing_proof_before_new_stage(
    tmp_path, value
):
    _, cap, _, _ = run_file_report(tmp_path, value=value, include_target=False)
    assert cap["inline_table_local_association_proven"] is False
    assert cap["owner_path_validation_performed"] is False
    assert cap["candidate_value_source_bytes_loaded"] == 0
    assert (
        cap["candidate_metadata_preflight_performed"] is False
        and cap["candidate_metadata_prospective_entry_count"] is None
    )
    assert cap["candidate_lookup_complete"] is None and cap["runtime_context_read_attempts"] == 0


@pytest.mark.parametrize(
    "owner",
    [
        "assets/owner.js",
        "a/b/owner.js",
        "a/deep/assets/owner.js",
        "under_score/with-dash/owner.js",
        ".hidden/assets/owner.js",
    ],
)
def test_runtime_file_conditional_parent_step_uses_owner_metadata_without_hardcoded_archive_root(
    tmp_path, owner
):
    report, cap, target, _ = run_file_report(tmp_path, owner=owner)
    assert cap["candidate_entry"]["relative_path"] == target
    assert cap["owner_path_codepoints_checked"] == len(owner)
    assert cap["owner_path_character_checks"] <= 12 * len(owner)
    assert cap["candidate_import_site_reverified"] is False
    assert report["runtime_symbol_key_getter_file_capture"]["candidate_full_range_mapped"] is True


@pytest.mark.parametrize(
    "owner",
    [
        "a%20b/assets/owner.js",
        "a?b/assets/owner.js",
        "a#b/assets/owner.js",
        "a b/assets/owner.js",
        "π/assets/owner.js",
    ],
)
def test_runtime_file_valid_index_but_unsupported_url_namespace_subset_is_scoped_refusal(
    tmp_path, owner
):
    _, cap, _, _ = run_file_report(tmp_path, owner=owner, include_target=False)
    assert cap["inline_table_local_association_proven"] is True
    assert cap["candidate_failure_kind"] == "candidate_owner_path_unsupported"
    assert cap["candidate_metadata_preflight_performed"] is False
    assert cap["candidate_value_validation_performed"] is False
    assert cap["candidate_index_entries_seen"] == cap["runtime_context_read_attempts"] == 0


def test_runtime_file_archive_root_owner_refuses_parent_escape_without_root_guess(tmp_path):
    _, cap, _, _ = run_file_report(tmp_path, owner="owner.js", include_target=False)
    assert cap["candidate_failure_kind"] == "candidate_relative_base_outside_archive"
    assert cap["candidate_path_constructed"] is False and cap["candidate_entry"] is None
    assert cap["candidate_metadata_work_reserved_units"] == cap["context_bytes_read"] == 0


@pytest.mark.parametrize("size", [1, 32767, 32768, 32769, 70000])
def test_runtime_file_entry_start_window_is_whole_if_short_and_explicit_prefix_if_long(
    tmp_path, size
):
    body = b"x" * size
    report, cap, target, starts = run_file_report(tmp_path, target_body=body)
    [obs] = report["sources"][0]["runtime_symbol_key_getter_file_observations"]
    assert obs["context"] == body[:32768].decode()
    assert obs["context_start"] == starts[target]
    assert obs["context_bytes"] == cap["context_bytes_read"] == min(size, 32768)
    assert obs["context_truncated"] is cap["candidate_context_truncated"] is (size > 32768)
    assert cap["runtime_context_read_attempts"] == 1
    assert obs["key_span_in_context"] is obs["getter_candidate_in_context"] is False


@pytest.mark.parametrize(
    "body",
    [b"\xff", b"x" * 32767 + b"\xc3\xa9", b"x" * 100 + b"\xfe"],
    ids=["invalid-leading-byte", "split-utf8-boundary", "invalid-interior-byte"],
)
def test_runtime_file_utf8_failure_retains_one_attempt_work_and_reservation_without_retry(
    tmp_path, body
):
    report, cap, _, _ = run_file_report(tmp_path, target_body=body)
    assert cap["reason"] == "context_utf8_unavailable"
    assert cap["runtime_context_read_attempts"] == 1
    assert cap["context_bytes_read"] == min(len(body), 32768)
    assert cap["candidate_metadata_work_reserved_units"] > 0
    assert (
        cap["candidate_metadata_work_remaining_units"]
        == 8388608 - cap["candidate_metadata_work_reserved_units"]
    )
    assert (
        cap["candidate_entry"] is not None and cap["inline_table_local_association_proven"] is True
    )
    assert report["sources"][0]["runtime_symbol_key_getter_file_observations"] == []


@pytest.mark.parametrize("aliases", [1, 2, 3])
def test_runtime_file_target_range_logical_aliases_refuse_after_complete_owner_pass(
    tmp_path, aliases
):
    contents, target = file_contents()
    report, cap, _, _ = run_file_report(
        tmp_path, contents=contents, aliases={f"alias-{i}.js": target for i in range(aliases)}
    )
    j = len(contents) + aliases
    assert cap["candidate_path_match_count"] == cap["candidate_physical_match_count"] == 1
    assert cap["candidate_logical_owner_count"] == aliases + 1
    assert cap["candidate_owner_entries_seen"] == j and cap["candidate_range_comparisons"] == 2 * j
    assert cap["reason"] == "candidate_entry_range_ambiguous"
    assert cap["candidate_entry"] is None and cap["context_bytes_read"] == 0
    assert (
        cap["candidate_metadata_work_actual_counter_upper_bound_units"]
        == cap["candidate_metadata_work_reserved_units"]
    )
    assert report["sources"][0]["runtime_symbol_key_getter_file_observations"] == []


def test_runtime_file_nonjs_alias_keeps_exact_one_packed_js_owner(tmp_path):
    contents, target = file_contents()
    _, cap, _, _ = run_file_report(tmp_path, contents=contents, aliases={"alias.bin": target})
    assert cap["candidate_logical_owner_count"] == 1 and cap["captured_count"] == 1
    assert cap["candidate_metadata_prospective_entry_count"] == len(contents)


@pytest.mark.parametrize("state", ["missing", "unpacked", "link", "nonjs", "near_names"])
def test_runtime_file_scoped_missing_never_uses_excluded_or_nearest_payload(tmp_path, state):
    contents, target = file_contents(include_target=False)
    extra = None
    if state == "unpacked":
        extra = {target: {"size": 12, "unpacked": True}}
    elif state == "link":
        extra = {target: {"link": "other-0.js"}}
    elif state == "nonjs":
        contents[target + ".bin"] = b"PRIVATE_FILE_NONJS_PAYLOAD"
    elif state == "near_names":
        contents[target.upper()] = b"PRIVATE_FILE_CASE_DISTRACTOR"
        contents["other/" + target] = b"PRIVATE_FILE_PREFIX_DISTRACTOR"
        contents[target.replace("a1b2", "ffff")] = b"PRIVATE_FILE_STALE_DISTRACTOR"
    report, cap, _, _ = run_file_report(tmp_path, contents=contents, extra=extra)
    assert cap["candidate_lookup_complete"] is True and cap["candidate_path_match_count"] == 0
    assert cap["candidate_owner_lookup_performed"] is False
    assert cap["candidate_owner_lookup_complete"] is cap["candidate_logical_owner_count"] is None
    assert cap["candidate_range_comparisons"] == 0 and cap["candidate_entry"] is None
    assert (
        cap["candidate_metadata_work_actual_counter_upper_bound_units"]
        < cap["candidate_metadata_work_reserved_units"]
    )
    assert (
        cap["candidate_metadata_work_remaining_units"]
        == 8388608 - cap["candidate_metadata_work_reserved_units"]
    )
    assert cap["reason"] == "candidate_path_absent_in_validated_packed_js_entries"
    assert cap["context_bytes_read"] == 0 and "PRIVATE_FILE_" not in json.dumps(report)


def test_runtime_file_empty_validated_candidate_is_metadata_only_without_context_attempt(tmp_path):
    _, cap, _, _ = run_file_report(tmp_path, target_body=b"")
    assert cap["candidate_entry"]["size"] == 0 and cap["candidate_full_range_mapped"] is True
    assert cap["reason"] == "candidate_entry_empty"
    assert cap["context_bytes_read"] == cap["runtime_context_read_attempts"] == 0
    assert cap["candidate_context_truncated"] is None


@pytest.mark.parametrize("inside", [False, True])
def test_runtime_file_requires_entire_candidate_range_in_current_map_even_if_prefix_fits(
    tmp_path, inside
):
    from tests.integration.utils.codex_handoff import _plugin_source_references

    bundle, resources = resources_for(tmp_path)
    contents, target = file_contents(target_body=b"x" * 50000)
    candidate = contents.pop(target)
    contents["gap.bin"] = b"g" * 256
    contents[target] = candidate
    starts = write_file_archive(resources, contents)
    limit = starts[target] + 20 if inside else starts[target] - 20
    source = _plugin_source_references(
        resources, resources / "app.asar", limit, runtime_context_policy="file-v1"
    )
    cap = source["runtime_symbol_key_getter_file_capture"]
    assert cap["inline_table_local_association_proven"] is True
    assert cap["candidate_entry"]["offset"] == starts[target]
    assert cap["candidate_full_range_mapped"] is False
    assert cap["reason"] == "candidate_entry_outside_mapped_prefix"
    assert cap["runtime_context_read_attempts"] == cap["context_bytes_read"] == 0
    assert source["runtime_symbol_key_getter_file_observations"] == []


@pytest.mark.parametrize("work,fits", [(0, True), (8388608, True), (8388609, False)])
def test_runtime_file_scalar_report_budget_exact_threshold_and_one_over(work, fits):
    from tests.integration.utils.codex_handoff import _plugin_runtime_file_reserve

    state = {}
    assert _plugin_runtime_file_reserve(work, state) is fits
    assert state.get("file_metadata_reserved_units", 0) == (work if fits else 0)
    if work == 8388608:
        assert _plugin_runtime_file_reserve(1, state) is False
        assert state["file_metadata_reserved_units"] == 8388608


@pytest.mark.parametrize("path_size", [1022, 1023])
def test_runtime_file_real_feasible_comparison_cap_precedes_concat_or_metadata_loops(
    tmp_path, path_size
):
    owner = "x" * (path_size - 28) + "/assets/owner.js"
    contents, target = file_contents(owner=owner)
    assert len(target) == path_size
    root = owner.split("/")[0]
    for i in range(8192 - len(contents)):
        contents[f"{root}/empty-{i}.js"] = b""
    report, cap, _, _ = run_file_report(tmp_path, owner=owner, contents=contents)
    assert cap["candidate_metadata_prospective_entry_count"] == 8192
    assert cap["candidate_metadata_prospective_path_codepoints"] == path_size
    assert cap["candidate_metadata_prospective_work_units"] == 8192 * (path_size + 2)
    assert cap["inline_table_local_association_proven"] is True
    assert cap["candidate_value_source_bytes_loaded"] == 4 and cap[
        "owner_path_codepoints_checked"
    ] == len(owner)
    if path_size == 1022:
        assert cap["candidate_metadata_work_cap_fits"] is True
        assert cap["candidate_metadata_work_reserved_units"] == 8388608
        assert cap["candidate_metadata_work_remaining_units"] == 0
        assert cap["candidate_index_entries_seen"] == cap["candidate_path_comparisons"] == 8192
        assert cap["candidate_range_comparisons"] == 16384 and cap["captured_count"] == 1
    else:
        assert cap["reason"] == "candidate_metadata_work_limit"
        assert cap["candidate_metadata_work_cap_fits"] is False
        assert (
            cap["candidate_metadata_work_reserved_units"] == 0
            and cap["candidate_metadata_work_remaining_units"] == 8388608
        )
        assert (
            cap["candidate_path_constructed"]
            is cap["candidate_lookup_performed"]
            is cap["candidate_owner_lookup_performed"]
            is False
        )
        assert (
            cap["candidate_path_utf8_bytes"]
            is cap["candidate_lookup_complete"]
            is cap["candidate_path_match_count"]
            is None
        )
        assert (
            cap["candidate_owner_lookup_complete"] is cap["candidate_logical_owner_count"] is None
        )
        assert cap["candidate_entry"] is cap["table_owner_entry"] is None
        assert (
            cap["candidate_index_entries_seen"]
            == cap["candidate_path_comparisons"]
            == cap["candidate_range_comparisons"]
            == 0
        )
        assert (
            cap["candidate_metadata_work_actual_counter_upper_bound_units"]
            == cap["runtime_context_read_attempts"]
            == cap["context_bytes_read"]
            == 0
        )
        assert cap["candidate_string_work_upper_bound"] > 0
        assert report["sources"][0]["runtime_symbol_key_getter_file_observations"] == []


@pytest.mark.parametrize("path_size", [4096, 4097])
def test_runtime_file_candidate_length_boundary_is_numeric_before_concatenation(
    tmp_path, path_size
):
    owner = "x" * (path_size - 28) + "/assets/owner.js"
    contents, target = file_contents(owner=owner, include_target=path_size == 4096)
    assert len(target) == path_size
    report, cap, _, _ = run_file_report(tmp_path, owner=owner, contents=contents)
    assert cap["candidate_metadata_prospective_path_codepoints"] == path_size
    if path_size == 4096:
        assert cap["captured_count"] == 1 and cap["candidate_path_utf8_bytes"] == path_size
    else:
        assert cap["reason"] == "candidate_path_limit"
        assert cap["candidate_metadata_preflight_performed"] is False
        assert cap["candidate_metadata_prospective_work_units"] is None
        assert (
            cap["candidate_path_constructed"] is False and cap["candidate_path_utf8_bytes"] is None
        )
        assert cap["candidate_index_entries_seen"] == cap["context_bytes_read"] == 0
        assert (
            report["runtime_symbol_key_getter_file_capture"][
                "candidate_metadata_prospective_path_codepoints"
            ]
            == path_size
        )


@pytest.mark.parametrize("reserved", [0, 77, 8388608])
def test_runtime_file_stage_latch_rejects_stale_calls_without_revalidating_or_refunding(reserved):
    from tests.integration.utils.codex_handoff import (
        _plugin_runtime_context_capture,
        _plugin_runtime_file_prepare,
    )

    state = {"file_stage_attempted": True, "file_metadata_reserved_units": reserved}
    before = dict(state)
    cap = _plugin_runtime_context_capture("file-v1")
    assert _plugin_runtime_file_prepare(b"", [], ("ui/assets/owner.js", 0, 0), cap, state) is None
    assert state == before
    assert cap["reason"] == "candidate_metadata_lookup_incomplete"
    assert (
        cap["owner_path_validation_performed"]
        is cap["candidate_value_validation_performed"]
        is False
    )
    assert cap["candidate_metadata_preflight_performed"] is False
    assert cap["candidate_index_entries_seen"] == cap["candidate_value_source_bytes_loaded"] == 0


@pytest.mark.parametrize("scenario", ["success", "missing", "utf8", "unfunded"])
def test_runtime_file_later_owner_ambiguity_keeps_budget_history_without_new_queries(
    tmp_path, scenario
):
    bundle, resources = resources_for(tmp_path)
    owner = "ui/assets/owner.js"
    if scenario == "unfunded":
        owner = "x" * 995 + "/assets/owner.js"
    contents, target = file_contents(
        owner=owner,
        include_target=scenario != "missing",
        target_body=b"\xff" if scenario == "utf8" else b"// current synthetic",
    )
    if scenario == "unfunded":
        directory = owner.split("/")[0]
        for i in range(8192 - len(contents)):
            contents[f"{directory}/empty-{i}.js"] = b""
    contents["prior.js"] = b"'plugin/install';'plugin/installed';var m={fGFs(e,t,n){}};"
    for i in range(3):
        write_file_archive(
            resources, contents if i == 0 else file_contents()[0], filename=f"{i}.asar"
        )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="file-v1")
    cap = report["runtime_symbol_key_getter_file_capture"]
    first = report["sources"][0]["runtime_symbol_key_getter_file_capture"]
    assert (
        cap["reason"] == "global_entry_ambiguity" and cap["candidate_provenance_discarded"] is True
    )
    assert cap["table_owner_entry"] is cap["candidate_entry"] is None
    assert cap["inline_table_local_association_proven"] is False
    assert cap["candidate_metadata_preflight_count"] == 1
    assert (
        cap["candidate_metadata_prospective_work_units"]
        == first["candidate_metadata_prospective_work_units"]
    )
    assert (
        cap["candidate_metadata_work_reserved_units"]
        == first["candidate_metadata_work_reserved_units"]
    )
    assert (
        cap["candidate_metadata_work_remaining_units"]
        == 8388608 - cap["candidate_metadata_work_reserved_units"]
    )
    for source in report["sources"]:
        c = source["runtime_symbol_key_getter_file_capture"]
        assert source["runtime_symbol_key_getter_file_observations"] == []
        assert (
            c["candidate_metadata_work_remaining_units"]
            == cap["candidate_metadata_work_remaining_units"]
        )
        assert c["table_owner_entry"] is c["candidate_entry"] is None
    for source in report["sources"][1:]:
        c = source["runtime_symbol_key_getter_file_capture"]
        assert c["candidate_index_entries_seen"] == c["candidate_metadata_work_reserved_units"] == 0
        assert c["candidate_metadata_preflight_performed"] is False
    assert len(report["sources"][0]["references"]) == 2
    assert len(report["sources"][0]["module_observations"]) == 1
    if scenario == "unfunded":
        assert cap["candidate_metadata_work_cap_fits"] is False
        assert (
            cap["candidate_metadata_work_reserved_units"]
            == cap["candidate_index_entries_seen"]
            == 0
        )
        assert cap["context_bytes_read"] == 0
    else:
        assert cap["candidate_metadata_work_reserved_units"] > 0
    if scenario in ("success", "utf8"):
        assert cap["runtime_context_read_attempts"] == 1 and cap["context_bytes_read"] > 0


@pytest.mark.parametrize("prior", [14, 15, 16])
def test_runtime_file_last_record_slot_never_displaces_prior_observations(tmp_path, prior):
    contents, _ = file_contents()
    contents["prior.js"] = b"'plugin/install';" * 7 + b"'plugin/installed';" * 7
    if prior >= 15:
        contents["prior.js"] += b"var m={fGFs(e,t,n){}};"
    if prior == 16:
        contents["prior.js"] += b"'plugin/install';'plugin/installed';"
    report, cap, _, _ = run_file_report(tmp_path, contents=contents)
    source = report["sources"][0]
    assert (
        cap["combined_records_exported"]
        == cap["combined_context_segments_exported"]
        == min(16, prior + 1)
    )
    assert len(source["references"]) + len(source["module_observations"]) == prior
    assert cap["runtime_context_read_attempts"] == int(prior < 16)
    if prior == 16:
        assert (
            cap["reason"] == "observation_budget"
            and cap["candidate_metadata_preflight_performed"] is False
        )
        assert (
            cap["candidate_value_source_bytes_loaded"] == cap["candidate_index_entries_seen"] == 0
        )


@pytest.mark.parametrize("stage", ["broad", "member"])
@pytest.mark.parametrize("invalid", [False, True])
def test_runtime_file_any_previous_runtime_read_blocks_all_candidate_work(tmp_path, stage, invalid):
    bundle, resources = resources_for(tmp_path)
    prior = (b"\xff" if invalid else b"") + (
        b"x.__rspack_esm_ids;" if stage == "broad" else member_runtime_body()
    )
    write_file_archive(resources, {"prior.js": prior}, filename="0.asar")
    write_file_archive(resources, file_contents()[0], filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="file-v1")
    cap = report["sources"][1]["runtime_symbol_key_getter_file_capture"]
    assert cap["reason"] == "runtime_window_already_read"
    assert cap["probe_performed"] is cap["candidate_metadata_preflight_performed"] is False
    assert cap["owner_path_validation_performed"] is False
    assert cap["candidate_value_source_bytes_loaded"] == cap["candidate_index_entries_seen"] == 0
    assert cap["candidate_metadata_work_reserved_units"] == 0
    assert report["runtime_symbol_key_getter_file_capture"]["total_runtime_context_bytes_read"] > 0


@pytest.mark.parametrize("aliases", [1, 2])
def test_runtime_file_table_owner_aliases_refuse_before_new_value_path_or_budget_stage(
    tmp_path, aliases
):
    contents, _ = file_contents()
    _, cap, _, _ = run_file_report(
        tmp_path,
        contents=contents,
        aliases={f"owner-alias-{i}.js": "ui/assets/owner.js" for i in range(aliases)},
    )
    assert cap["reason"] == "ambiguous_entry_range"
    assert cap["probe_performed"] is cap["owner_path_validation_performed"] is False
    assert (
        cap["candidate_metadata_prospective_work_units"] is None
        and cap["candidate_metadata_work_reserved_units"] == 0
    )
    assert cap["candidate_entry"] is cap["table_owner_entry"] is None


def test_runtime_file_prefix_budget_remains_separate_from_candidate_payload(tmp_path):
    contents, _ = file_contents(target_body=b"x" * 70000)
    contents["prefix.js"] = (
        entry_prefix_body(rpc_count=14).replace(b"var modules={fGFs(e,t,n){}};", b"") + b" " * 60000
    )
    report, cap, _, _ = run_file_report(tmp_path, contents=contents)
    source = report["sources"][0]
    assert source["entry_prefix_capture"]["prefix_bytes_read"] == 32768
    assert len(source["entry_prefix_observations"]) == 1
    assert cap["context_bytes_read"] == cap["total_runtime_context_bytes_read"] == 32768
    assert cap["combined_records_exported"] == cap["combined_context_segments_exported"] == 16
    assert report["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0


@pytest.mark.parametrize("state", ["missing", "empty", "nonasar", "unsafe", "partial_overlap"])
def test_runtime_file_unvalidated_sources_leave_candidate_budget_and_counts_unknown(
    tmp_path, state
):
    bundle, resources = resources_for(tmp_path)
    if state == "empty":
        (resources / "app.asar").write_bytes(b"")
    elif state == "nonasar":
        (resources / "public.js").write_bytes(b"PRIVATE_FILE_STANDALONE")
    elif state != "missing":
        files = {"public.js": {"offset": "0", "size": 9}}
        if state == "unsafe":
            files = {"../public.js": {"offset": "0", "size": 9}}
        else:
            files["partial.js"] = {"offset": "1", "size": 8}
        (resources / "app.asar").write_bytes(canonical_asar({"files": files}, b"p.u=xxxx;"))
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="file-v1")
    cap = report["runtime_symbol_key_getter_file_capture"]
    assert len(cap) == 155
    assert cap["candidate_metadata_preflight_performed"] is False
    assert (
        cap["candidate_metadata_prospective_entry_count"]
        is cap["candidate_metadata_prospective_work_units"]
        is None
    )
    assert (
        cap["candidate_metadata_work_reserved_units"]
        == cap["candidate_index_entries_seen"]
        == cap["context_bytes_read"]
        == 0
    )
    assert cap["candidate_metadata_work_remaining_units"] == 8388608
    assert "PRIVATE_FILE_STANDALONE" not in json.dumps(report)


@pytest.mark.parametrize(
    "policy", [None, "key-v1", "member-v1", "getter-v1", "tail-v1", "span-v1", "pair-v1", "map-v1"]
)
def test_runtime_file_existing_modes_have_no_candidate_family_budget_or_work_fields(
    tmp_path, policy
):
    bundle, resources = resources_for(tmp_path)
    write_file_archive(resources, file_contents()[0])
    report = bundled_plugin_lifecycle(
        bundle, **({"runtime_context_policy": policy} if policy else {})
    )
    assert "runtime_symbol_key_getter_file_capture" not in report
    assert "candidate_metadata_prospective_work_units" not in json.dumps(report)
    assert "candidate_entry" not in json.dumps(report)
    if policy == "map-v1":
        assert report["runtime_symbol_key_getter_map_capture"]["captured_count"] == 1
    if policy == "pair-v1":
        assert report["runtime_symbol_key_getter_other_pair_capture"]["pair_read_attempts"] == 2


@pytest.mark.parametrize("policy", ["FILE-v1", "file-v2", "UNTRUSTED_FILE_POLICY"])
def test_runtime_file_invalid_policy_rejects_before_io_without_echo(tmp_path, monkeypatch, policy):
    bundle, _ = resources_for(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("Invalid file policy must precede IO")

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "stat", forbidden)
        with pytest.raises(ValueError, match="^Unsupported runtime context policy$"):
            bundled_plugin_lifecycle(bundle, runtime_context_policy=policy)


def test_runtime_file_one_actual_open_map_parse_and_no_excluded_payload(tmp_path, monkeypatch):
    from tests.integration.utils import codex_handoff

    bundle, resources = resources_for(tmp_path)
    contents, target = file_contents()
    contents["private.bin"] = b"PRIVATE_FILE_EXCLUDED_PAYLOAD"
    write_file_archive(
        resources,
        contents,
        aliases={"target-alias.bin": target},
        extra={
            "unpacked.js": {"size": 123, "unpacked": True},
            "linked.js": {"link": "unpacked.js"},
        },
    )
    path = resources / "app.asar"
    original_open, original_map, original_json = Path.open, codex_handoff.mmap.mmap, json.loads
    calls = []

    def observe_open(source, *args, **kwargs):
        assert source == path
        calls.append("open")
        return original_open(source, *args, **kwargs)

    def observe_map(*args, **kwargs):
        calls.append("map")
        return original_map(*args, **kwargs)

    def observe_json(*args, **kwargs):
        calls.append("parse")
        return original_json(*args, **kwargs)

    # Forward real IO/parser boundaries; matching, metadata lookups and reads stay real.
    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", observe_open)
        boundary.setattr(codex_handoff.mmap, "mmap", observe_map)
        boundary.setattr(codex_handoff.json, "loads", observe_json)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="file-v1")
    assert calls == ["open", "map", "parse"]
    assert report["runtime_symbol_key_getter_file_capture"]["captured_count"] == 1
    assert "PRIVATE_FILE_EXCLUDED_PAYLOAD" not in json.dumps(report)


def test_runtime_file_partial_path_forecast_survives_later_owner_ambiguity_without_funding(
    tmp_path,
):
    bundle, resources = resources_for(tmp_path)
    owner = "x" * (4097 - 28) + "/assets/owner.js"
    contents, _ = file_contents(owner=owner, include_target=False)
    write_file_archive(resources, contents, filename="0.asar")
    write_file_archive(resources, file_contents()[0], filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="file-v1")
    cap = report["runtime_symbol_key_getter_file_capture"]
    assert cap["reason"] == "global_entry_ambiguity"
    assert cap["candidate_metadata_prospective_path_codepoints"] == 4097
    assert (
        cap["candidate_metadata_prospective_work_units"]
        is cap["candidate_metadata_work_cap_fits"]
        is None
    )
    assert cap["candidate_metadata_preflight_count"] == 0
    assert cap["candidate_index_entries_seen"] == cap["candidate_metadata_work_reserved_units"] == 0
    assert cap["candidate_metadata_work_remaining_units"] == 8388608
    assert cap["candidate_entry"] is cap["table_owner_entry"] is None


def test_runtime_file_closed_earlier_candidate_map_is_not_reopened_when_old_ambiguities_increase(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    contents, _ = file_contents()
    owner = "ui/assets/owner.js"
    paths = [resources / "0.asar", resources / "1.asar"]
    write_file_archive(
        resources, {owner: entry_prefix_body(rpc_count=16) + contents[owner]}, filename="0.asar"
    )
    write_file_archive(
        resources, {f"other-{i}.js": member_runtime_body() for i in range(3)}, filename="1.asar"
    )
    original = Path.open
    opened = []

    def once(source, *args, **kwargs):
        opened.append(source)
        assert opened.count(source) == 1
        return original(source, *args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", once)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="file-v1")
    cap = report["runtime_symbol_key_getter_file_capture"]
    assert opened == paths
    assert cap["reason"] == "candidate_map_unavailable"
    assert (
        cap["owner_path_validation_performed"]
        is cap["candidate_metadata_preflight_performed"]
        is False
    )
    assert cap["candidate_index_entries_seen"] == cap["runtime_context_read_attempts"] == 0


def test_runtime_file_shared_256mib_prefix_and_source_caps_never_open_or_read_later_target(
    tmp_path, monkeypatch
):
    bundle, resources = resources_for(tmp_path)
    contents, target = file_contents(include_target=False)
    offset = sum(map(len, contents.values()))
    starts = write_file_archive(
        resources,
        contents,
        filename="00.asar",
        extra={target: {"offset": str(offset), "size": BYTE_LIMIT + 256}},
    )
    origin = starts[next(iter(contents))]
    path = resources / "00.asar"
    with path.open("r+b") as stream:
        stream.seek(BYTE_LIMIT + 1)
        stream.write(b"PRIVATE_FILE_OUTSIDE_PREFIX")
        stream.truncate(origin + offset + BYTE_LIMIT + 256)
    for i in range(1, 17):
        write_file_archive(resources, file_contents()[0], filename=f"{i:02}.asar")
    original = Path.open
    opened = []

    def bounded(source, *args, **kwargs):
        assert source == path
        opened.append(source)
        return original(source, *args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", bounded)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="file-v1")
    cap = report["runtime_symbol_key_getter_file_capture"]
    assert (
        opened == [path] and len(report["sources"]) == 16 and report["source_limit_reached"] is True
    )
    assert cap["reason"] == "candidate_entry_outside_mapped_prefix"
    assert cap["candidate_full_range_mapped"] is False
    assert cap["candidate_metadata_work_reserved_units"] > 0
    assert cap["runtime_context_read_attempts"] == cap["context_bytes_read"] == 0
    for source in report["sources"][1:]:
        c = source["runtime_symbol_key_getter_file_capture"]
        assert source["read_status"] == "byte_budget"
        assert c["candidate_metadata_work_reserved_units"] == 0
        assert (
            c["candidate_metadata_work_remaining_units"]
            == cap["candidate_metadata_work_remaining_units"]
        )
    assert "PRIVATE_FILE_OUTSIDE_PREFIX" not in json.dumps(report)


def test_runtime_file_global_record_and_physical_context_limits_remain_256(tmp_path):
    bundle, resources = resources_for(tmp_path)
    contents, _ = file_contents()
    contents["prior.js"] = (
        b"'plugin/install';" * 7 + b"'plugin/installed';" * 7 + b"var m={fGFs(e,t,n){}};"
    )
    write_file_archive(resources, contents, filename="00.asar")
    for i in range(1, 16):
        write_file_archive(
            resources,
            {"prior.js": b"'plugin/install';" * 8 + b"'plugin/installed';" * 8},
            filename=f"{i:02}.asar",
        )
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="file-v1")
    cap = report["runtime_symbol_key_getter_file_capture"]
    assert cap["combined_records_exported"] == cap["combined_context_segments_exported"] == 256
    assert cap["captured_count"] == cap["runtime_context_read_attempts"] == 1
    reservations = [
        s["runtime_symbol_key_getter_file_capture"]["candidate_metadata_work_reserved_units"]
        for s in report["sources"]
    ]
    assert (
        sum(reservations) == cap["candidate_metadata_work_reserved_units"]
        and sum(x > 0 for x in reservations) == 1
    )
    for source in report["sources"]:
        c = source["runtime_symbol_key_getter_file_capture"]
        assert c["combined_records_exported"] == c["combined_context_segments_exported"] == 16
        assert (
            c["candidate_metadata_work_remaining_units"]
            == cap["candidate_metadata_work_remaining_units"]
        )


def write_read_archive(
    resources,
    body=b"export const syntheticRange=1;",
    *,
    gap=100000,
    aliases=0,
    value=b"a1b2",
    prior=0,
    interior=None,
    alias_suffix=".js",
    target_kind="packed",
    declared_size=None,
    owner_aliases=0,
):
    contents, target = file_contents(value, target_body=body)
    if interior is not None:
        custom = inline_map_contents(interior)
        contents["ui/assets/owner.js"] = custom["candidate.js"]
    if prior:
        count = min(prior, 14)
        contents["prior.js"] = b"'plugin/install';" * (count // 2) + b"'plugin/installed';" * (
            count - count // 2
        )
        if prior >= 15:
            contents["prior.js"] += b"var m={fGFs(e,t,n){}};"
        if prior == 16:
            contents["prior.js"] += b"'plugin/install';'plugin/installed';"
    payload = bytearray()
    files = {}

    def put(name, record):
        node = files
        parts = name.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part, {"files": {}})["files"]
        node[parts[-1]] = record

    owner_record = None
    for name, data in contents.items():
        if name != target:
            current = {"offset": str(len(payload)), "size": len(data)}
            put(name, current)
            if name == "ui/assets/owner.js":
                owner_record = current
            payload.extend(data)
    record = {"offset": str(gap), "size": len(body) if declared_size is None else declared_size}
    if target_kind == "packed":
        put(target, record)
    elif target_kind == "unpacked":
        put(target, {"size": len(body), "unpacked": True})
    elif target_kind == "link":
        put(target, {"link": "ui/assets/owner.js"})
    elif target_kind == "nonjs":
        put(target + ".bin", record)
    for index in range(owner_aliases):
        put(f"owner-alias-{index}.js", dict(owner_record))
    for index in range(aliases):
        put(f"range-alias-{index}{alias_suffix}", dict(record))
    header = canonical_asar({"files": files}, b"")
    path = resources / "app.asar"
    with path.open("wb") as stream:
        stream.write(header)
        stream.write(payload)
        stream.seek(len(header) + gap)
        stream.write(body)
        stream.truncate(len(header) + gap + len(body))
    return path, len(header) + len(payload), len(header) + gap, target


def run_read_source(
    tmp_path,
    body=b"export const syntheticRange=1;",
    *,
    gap=100000,
    aliases=0,
    state=None,
    **fixture_options,
):
    from tests.integration.utils import codex_handoff as observer

    _, resources = resources_for(tmp_path)
    path, limit, start, target = write_read_archive(
        resources, body, gap=gap, aliases=aliases, **fixture_options
    )
    source = observer._plugin_source_references(
        resources, path, limit, key_state=state, runtime_context_policy="read-v1"
    )
    return source, source["runtime_symbol_key_getter_read_capture"], start, target


def test_runtime_read_canonical_sparse_outside_prefix_uses_same_fd_one_context(tmp_path):
    bundle, resources = resources_for(tmp_path)
    body = b"export const syntheticRange=1;"
    _, _, start, target = write_read_archive(resources, body, gap=BYTE_LIMIT + 1024)
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="read-v1")
    [source] = report["sources"]
    capture = source["runtime_symbol_key_getter_read_capture"]
    [observation] = source["runtime_symbol_key_getter_read_observations"]
    assert capture["reason"] == "captured_unresolved"
    assert capture["candidate_full_range_mapped"] is False
    assert capture["range_full_entry_in_opened_file"] is True
    assert capture["range_wholly_outside_prefix"] is True
    assert observation["candidate_entry"]["relative_path"] == target
    assert observation["context_start"] == start
    assert observation["context"] == body.decode()
    assert observation["context_bytes"] == len(body)
    assert source["bytes_scanned"] == BYTE_LIMIT
    assert capture["range_requested_bytes"] == capture["range_returned_bytes"] == len(body)
    assert capture["runtime_context_read_attempts"] == capture["range_read_calls"] == 1
    assert capture["range_snapshot_field_comparisons"] == 15
    assert capture["range_regular_file_checks"] == 3
    assert len(capture) == 187 and len(capture["range_limits"]) == 14
    assert len(observation) == 92
    assert len(report["runtime_context_selection"]) == 31
    assert report["runtime_symbol_key_getter_read_capture"] == capture


def observe_read_boundary(
    monkeypatch, path, *, failure=None, change=None, phase=2, time_model=None
):
    from types import SimpleNamespace

    from tests.integration.utils import codex_handoff as observer

    original_open, original_stat = Path.open, os.fstat
    original_path_stat = Path.stat
    original_seek, original_read, original_map = os.lseek, os.read, observer.mmap.mmap
    calls = {"opens": 0, "maps": 0, "stats": 0, "seeks": 0, "reads": 0, "fd": None}

    def opened(target, *args, **kwargs):
        stream = original_open(target, *args, **kwargs)
        if target == path and args and args[0] == "rb":
            calls["opens"] += 1
            calls["fd"] = stream.fileno()
        return stream

    def stat_values(result):
        values = {
            key: getattr(result, key)
            for key in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode")
        }
        if hasattr(result, "st_birthtime_ns"):
            values["st_birthtime_ns"] = result.st_birthtime_ns
        return values

    def path_stat(target, *args, **kwargs):
        result = original_path_stat(target, *args, **kwargs)
        if target == path and time_model == "common-birthtime":
            values = stat_values(result)
            values.update(st_birthtime_ns=1, st_ctime_ns=1)
            return SimpleNamespace(**values)
        return result

    def snapshot(fd):
        if fd != calls["fd"]:
            return original_stat(fd)
        calls["stats"] += 1
        current = calls["stats"]
        if (failure == "pre-stat" and current == 2) or (
            failure in ("post-stat", "post-stat-short") and current == 3
        ):
            raise OSError("PRIVATE_RANGE_TEST_SECRET")
        result = original_stat(fd)
        if time_model == "common-birthtime":
            values = stat_values(result)
            values["st_birthtime_ns"] = 1
            result = SimpleNamespace(**values)
        if (change and current == phase) or (failure == "post-change-short" and current == 3):
            values = stat_values(result)
            field = change or "st_size"
            values[field] = 0o040755 if field == "st_mode" else values[field] + 1
            return SimpleNamespace(**values)
        return result

    def seek(fd, offset, whence):
        if fd == calls["fd"]:
            calls["seeks"] += 1
            if failure == "seek":
                raise OSError("PRIVATE_RANGE_TEST_SECRET")
        position = original_seek(fd, offset, whence)
        return position + 1 if fd == calls["fd"] and failure == "seek-position" else position

    def read(fd, length):
        if fd == calls["fd"]:
            calls["reads"] += 1
            if failure == "read":
                raise OSError("PRIVATE_RANGE_TEST_SECRET")
            if failure in ("short", "post-stat-short", "post-change-short"):
                return original_read(fd, length - 1)
            if failure == "eof":
                return original_read(fd, 0)
        return original_read(fd, length)

    def mapped(*args, **kwargs):
        calls["maps"] += 1
        return original_map(*args, **kwargs)

    # Inject OS-boundary faults only; archive, parser and observer remain real.
    if time_model is not None:
        monkeypatch.setattr(Path, "stat", path_stat)
    monkeypatch.setattr(Path, "open", opened)
    monkeypatch.setattr(os, "fstat", snapshot)
    monkeypatch.setattr(os, "lseek", seek)
    monkeypatch.setattr(os, "read", read)
    monkeypatch.setattr(observer.mmap, "mmap", mapped)
    return calls


@pytest.mark.parametrize(
    "size",
    [1, 16384, 32767, 32768, 32769, 70000],
    ids=["one", "half", "below", "exact", "above", "large"],
)
def test_runtime_read_real_partial_map_exact_prefix_and_accounting(tmp_path, size):
    body = b"x" * size
    source, cap, start, _ = run_read_source(tmp_path, body)
    [obs] = source["runtime_symbol_key_getter_read_observations"]
    n = min(size, 32768)
    assert obs["context"] == body[:n].decode()
    assert obs["context_start"] == cap["range_planned_context_start"] == start
    assert cap["range_planned_context_end"] == start + n
    assert (
        cap["context_bytes_read"]
        == cap["range_requested_bytes"]
        == cap["range_returned_bytes"]
        == n
    )
    assert cap["range_decode_input_bytes"] == cap["range_decoder_examined_bytes_upper_bound"] == n
    assert cap["range_runtime_bytes_reserved"] == n
    assert cap["range_regions_requested"] == cap["range_regions_returned"] == 1
    assert cap["runtime_context_read_attempts"] == cap["range_decode_attempts"] == 1
    assert obs["context_truncated"] is cap["candidate_context_truncated"] is (size > n)
    assert cap["candidate_full_range_mapped"] is False
    for flag in (
        "key_span_in_context",
        "target_value_in_context",
        "getter_candidate_in_context",
        "member_span_in_context",
        "inline_table_span_in_context",
        "js_shape_span_in_context",
    ):
        assert obs[flag] is False
    assert cap["range_mapped_prefix_bytes"] == source["bytes_scanned"] < start
    assert cap["total_runtime_context_bytes_read"] == n
    assert source["runtime_symbol_member_capture"]["shared_runtime_context_bytes_read"] == 0


@pytest.mark.parametrize("value", [b"0", b"babe", b"f" * 128], ids=["single", "fresh", "max-hex"])
def test_runtime_read_rederives_fresh_synthetic_value_without_stale_path(tmp_path, value):
    source, cap, _, target = run_read_source(tmp_path, value=value)
    assert cap["candidate_entry"]["relative_path"] == target
    assert cap["candidate_value_source_bytes_loaded"] == len(value)
    assert cap["candidate_value_byte_checks"] == 4 * len(value)
    assert len(source["runtime_symbol_key_getter_read_observations"]) == 1


@pytest.mark.parametrize(
    "body",
    [b"\xff", b"x" * 32767 + b"\xc3\xa9", b"x" * 100 + b"\xfe"],
    ids=["invalid-leading-byte", "split-utf8-boundary", "invalid-interior-byte"],
)
def test_runtime_read_utf8_failure_keeps_spent_bytes_and_single_attempt(tmp_path, body):
    source, cap, _, _ = run_read_source(tmp_path, body)
    assert cap["reason"] == "candidate_range_utf8_unavailable"
    assert cap["range_utf8_lossless"] is False
    assert cap["range_decode_attempts"] == cap["runtime_context_read_attempts"] == 1
    assert cap["context_bytes_read"] == cap["range_returned_bytes"] == min(len(body), 32768)
    assert cap["range_decode_input_bytes"] == cap["range_returned_bytes"]
    assert cap["range_runtime_bytes_reserved"] == min(len(body), 32768)
    assert cap["candidate_metadata_work_reserved_units"] > 0
    assert cap["candidate_entry"] is cap["table_owner_entry"] is None
    assert cap["inline_table_local_association_proven"] is False
    assert cap["range_planned_context_start"] is cap["range_planned_context_end"] is None
    assert cap["candidate_provenance_discarded"] is True
    assert source["runtime_symbol_key_getter_read_observations"] == []


def test_runtime_read_valid_multibyte_payload_decodes_once_without_replacement(tmp_path):
    body = "export const publicText='π😀';".encode()
    source, cap, _, _ = run_read_source(tmp_path, body)
    [obs] = source["runtime_symbol_key_getter_read_observations"]
    assert obs["context"].encode() == body
    assert obs["context_utf8_lossless"] is True
    assert cap["range_decode_attempts"] == 1


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("pre-stat", "candidate_range_pre_stat_error"),
        ("seek", "candidate_range_seek_error"),
        ("seek-position", "candidate_range_seek_offset_mismatch"),
        ("read", "candidate_range_read_error"),
        ("post-stat", "candidate_range_post_stat_error"),
        ("short", "candidate_range_short_read"),
        ("eof", "candidate_range_short_read"),
        ("post-stat-short", "candidate_range_post_stat_error"),
        ("post-change-short", "candidate_range_post_source_changed"),
    ],
    ids=[
        "pre-stat",
        "seek",
        "seek-offset",
        "read",
        "post-stat",
        "short",
        "eof",
        "stat-before-short",
        "change-before-short",
    ],
)
def test_runtime_read_os_boundary_failure_counters_no_partial_export(
    tmp_path, monkeypatch, failure, reason
):
    from tests.integration.utils import codex_handoff as observer

    _, resources = resources_for(tmp_path)
    body = b"public synthetic payload"
    path, limit, _, _ = write_read_archive(resources, body)
    state = observer._plugin_runtime_key_state()
    with monkeypatch.context() as boundary:
        calls = observe_read_boundary(boundary, path, failure=failure)
        source = observer._plugin_source_references(
            resources, path, limit, key_state=state, runtime_context_policy="read-v1"
        )
    cap = source["runtime_symbol_key_getter_read_capture"]
    assert cap["reason"] == cap["candidate_failure_kind"] == cap["range_failure_kind"] == reason
    assert calls["opens"] == calls["maps"] == 1
    assert cap["range_pre_fstat_calls"] + cap["range_post_fstat_calls"] == calls["stats"] - 1
    assert cap["range_seek_calls"] == calls["seeks"]
    assert cap["range_read_calls"] == calls["reads"]
    assert cap["runtime_context_read_attempts"] == 1 and state["range_attempted"] is True
    assert cap["range_runtime_bytes_reserved"] == state["range_bytes_reserved"] == len(body)
    expected = (
        0
        if failure in ("pre-stat", "seek", "seek-position", "read", "eof")
        else len(body) - int("short" in failure)
    )
    assert cap["context_bytes_read"] == cap["range_returned_bytes"] == expected
    assert cap["range_requested_bytes"] == (len(body) if calls["reads"] else 0)
    assert cap["range_post_fstat_calls"] == int(
        failure not in ("pre-stat", "seek", "seek-position", "read")
    )
    assert cap["range_decode_attempts"] == cap["range_decode_input_bytes"] == 0
    assert cap["range_snapshot_field_comparisons"] == 5 * cap["range_regular_file_checks"]
    assert cap["candidate_metadata_work_reserved_units"] > 0
    assert cap["candidate_provenance_discarded"] is True
    assert cap["candidate_entry"] is cap["table_owner_entry"] is None
    assert source["runtime_symbol_key_getter_read_observations"] == []
    assert "PRIVATE_RANGE_TEST_SECRET" not in json.dumps(source)
    counts = (cap["range_read_calls"], cap["range_seek_calls"], cap["range_pre_fstat_calls"])
    observer._plugin_runtime_read_observe(b"", {}, (), source, state)
    assert cap["reason"] == "candidate_range_attempt_already_funded"
    assert counts == (
        cap["range_read_calls"],
        cap["range_seek_calls"],
        cap["range_pre_fstat_calls"],
    )


@pytest.mark.parametrize(
    "field",
    ["st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode"],
    ids=["device", "inode", "size", "mtime", "ctime", "regular"],
)
@pytest.mark.parametrize("phase", [2, 3], ids=["before", "after"])
def test_runtime_read_same_fd_snapshot_change_refuses_and_discards(
    tmp_path, monkeypatch, field, phase
):
    from tests.integration.utils import codex_handoff as observer

    _, resources = resources_for(tmp_path)
    body = b"synthetic read snapshot"
    path, limit, _, _ = write_read_archive(resources, body)
    with monkeypatch.context() as boundary:
        calls = observe_read_boundary(boundary, path, change=field, phase=phase)
        source = observer._plugin_source_references(
            resources, path, limit, runtime_context_policy="read-v1"
        )
    cap = source["runtime_symbol_key_getter_read_capture"]
    assert cap["reason"] == (
        "candidate_range_pre_source_changed"
        if phase == 2
        else "candidate_range_post_source_changed"
    )
    assert cap["runtime_context_read_attempts"] == 1
    assert cap["range_read_calls"] == calls["reads"] == int(phase == 3)
    assert cap["range_returned_bytes"] == len(body) * int(phase == 3)
    assert cap["range_snapshot_field_comparisons"] == 5 * phase
    assert cap["range_regular_file_checks"] == phase
    assert cap["range_decode_attempts"] == 0
    assert cap["candidate_entry"] is cap["table_owner_entry"] is None
    assert cap["range_pre_snapshot_matches"] is cap["range_post_snapshot_matches"] is None
    assert cap["range_runtime_bytes_reserved"] == len(body)
    assert source["runtime_symbol_key_getter_read_observations"] == []


@pytest.mark.parametrize("field", ["st_mtime_ns", "st_ctime_ns"], ids=["mtime", "ctime"])
def test_runtime_read_initial_mtime_and_fd_ctime_changes_refuse_in_their_own_phase(
    tmp_path, monkeypatch, field
):
    from tests.integration.utils import codex_handoff as observer

    _, resources = resources_for(tmp_path)
    path, limit, _, _ = write_read_archive(resources)
    with monkeypatch.context() as boundary:
        calls = observe_read_boundary(
            boundary, path, change=field, phase=1, time_model="common-birthtime"
        )
        source = observer._plugin_source_references(
            resources, path, limit, runtime_context_policy="read-v1"
        )
    cap = source["runtime_symbol_key_getter_read_capture"]
    late = field == "st_ctime_ns"
    assert cap["reason"] == (
        "candidate_range_pre_source_changed" if late else "candidate_range_initial_source_changed"
    )
    assert calls["stats"] == (2 if late else 1)
    assert calls["seeks"] == calls["reads"] == 0
    assert cap["range_snapshot_field_comparisons"] == (10 if late else 5)
    assert cap["range_regular_file_checks"] == (2 if late else 1)
    assert cap["runtime_context_read_attempts"] == int(late)
    if late:
        assert cap["range_runtime_bytes_reserved"] == cap["range_planned_context_bytes"] > 0
    else:
        assert cap["range_runtime_bytes_reserved"] == 0
    assert cap["candidate_metadata_preflight_performed"] is late
    assert cap["inline_table_local_association_proven"] is False
    assert source["runtime_symbol_key_getter_read_observations"] == []


@pytest.mark.parametrize(
    "placement",
    ["inside", "straddle", "at-end", "one-gap"],
    ids=["mapped", "straddle", "exact-outside", "one-gap"],
)
def test_runtime_read_only_wholly_outside_ranges_are_eligible(tmp_path, placement):
    from tests.integration.utils import codex_handoff as observer

    _, resources = resources_for(tmp_path)
    body = b"synthetic candidate outside"
    path, _, start, _ = write_read_archive(resources, body)
    limit = {
        "inside": start + len(body),
        "straddle": start + 1,
        "at-end": start,
        "one-gap": start - 1,
    }[placement]
    source = observer._plugin_source_references(
        resources, path, limit, runtime_context_policy="read-v1"
    )
    cap = source["runtime_symbol_key_getter_read_capture"]
    permitted = placement in ("at-end", "one-gap")
    assert cap["captured_count"] == cap["runtime_context_read_attempts"] == int(permitted)
    assert cap["candidate_full_range_mapped"] is (placement == "inside")
    assert cap["range_full_entry_in_opened_file"] is True
    if not permitted:
        assert cap["reason"] == (
            "candidate_range_already_mapped"
            if placement == "inside"
            else "candidate_range_straddles_mapped_prefix"
        )
        assert cap["range_requested_bytes"] == cap["range_returned_bytes"] == 0


@pytest.mark.parametrize("aliases", [1, 2, 3], ids=["one", "two", "three"])
def test_runtime_read_complete_all_range_owner_pass_refuses_js_aliases(tmp_path, aliases):
    source, cap, _, _ = run_read_source(tmp_path, aliases=aliases)
    assert cap["reason"] == "candidate_entry_range_ambiguous"
    assert cap["candidate_logical_owner_count"] == aliases + 1
    assert cap["candidate_owner_entries_seen"] == cap["candidate_metadata_prospective_entry_count"]
    assert cap["candidate_range_comparisons"] == 2 * cap["candidate_owner_entries_seen"]
    assert cap["candidate_metadata_work_reserved_units"] > 0
    assert cap["range_read_calls"] == cap["runtime_context_read_attempts"] == 0
    assert source["runtime_symbol_key_getter_read_observations"] == []


def test_runtime_read_nonjs_alias_does_not_become_a_logical_js_owner(tmp_path):
    _, cap, _, _ = run_read_source(tmp_path, aliases=1, alias_suffix=".bin")
    assert cap["candidate_logical_owner_count"] == 1
    assert cap["captured_count"] == 1


@pytest.mark.parametrize("prior", [14, 15, 16], ids=["two-slots", "last-slot", "no-slot"])
def test_runtime_read_preserves_original_record_priority_and_strict_segments(tmp_path, prior):
    source, cap, _, _ = run_read_source(tmp_path, prior=prior)
    assert len(source["references"]) + len(source["module_observations"]) == prior
    assert (
        cap["combined_records_exported"]
        == cap["combined_context_segments_exported"]
        == min(16, prior + 1)
    )
    assert cap["runtime_context_read_attempts"] == int(prior < 16)
    if prior == 16:
        assert cap["reason"] == "observation_budget"
        assert cap["candidate_metadata_preflight_performed"] is False
        assert cap["range_binding_available"] is None


@pytest.mark.parametrize("stage", ["broad", "member"], ids=["broad", "member"])
@pytest.mark.parametrize("invalid", [False, True], ids=["valid-prior", "invalid-prior"])
def test_runtime_read_previous_actual_runtime_read_blocks_all_new_work(tmp_path, stage, invalid):
    bundle, resources = resources_for(tmp_path)
    prior = (b"\xff" if invalid else b"") + (
        b"x.__rspack_esm_ids;" if stage == "broad" else member_runtime_body()
    )
    write_file_archive(resources, {"prior.js": prior}, filename="0.asar")
    write_file_archive(resources, file_contents()[0], filename="1.asar")
    report = bundled_plugin_lifecycle(bundle, runtime_context_policy="read-v1")
    cap = report["sources"][1]["runtime_symbol_key_getter_read_capture"]
    assert cap["reason"] == "runtime_window_already_read"
    assert cap["range_read_calls"] == 0 and cap["probe_performed"] is False
    assert cap["candidate_metadata_preflight_performed"] is False
    assert cap["range_runtime_bytes_reserved"] == cap["range_pre_fstat_calls"] == 0


@pytest.mark.parametrize(
    "interior",
    [
        b'525659:"a1b2",5.25659e5:"a1b2"',
        b'525659:"a1b2",/*comment*/1:"x"',
        b"525659:{nested:1}",
        b'1:"525659:a1b2"',
        b'525659:"UPPER"',
    ],
    ids=["semantic-duplicate", "comment", "nested", "value-lookalike", "unsupported-value"],
)
def test_runtime_read_proof_or_value_refusal_never_reaches_payload_io(tmp_path, interior):
    source, cap, _, _ = run_read_source(tmp_path, interior=interior)
    assert cap["captured_count"] == cap["runtime_context_read_attempts"] == 0
    assert cap["range_seek_calls"] == cap["range_read_calls"] == cap["range_pre_fstat_calls"] == 0
    assert source["runtime_symbol_key_getter_read_observations"] == []


@pytest.mark.parametrize("reserved", [0, 8388608], ids=["funded", "unfunded"])
def test_runtime_read_metadata_reservation_is_separate_and_never_refunded(tmp_path, reserved):
    from tests.integration.utils import codex_handoff as observer

    state = observer._plugin_runtime_key_state()
    state["file_metadata_reserved_units"] = reserved
    _, cap, _, _ = run_read_source(tmp_path, state=state)
    if reserved:
        assert cap["reason"] == "candidate_metadata_work_limit"
        assert cap["candidate_metadata_work_cap_fits"] is False
        assert cap["candidate_index_entries_seen"] == cap["candidate_path_comparisons"] == 0
        assert cap["range_runtime_bytes_reserved"] == cap["range_read_calls"] == 0
        assert cap["candidate_path_constructed"] is False
    else:
        assert (
            cap["candidate_metadata_work_reserved_units"]
            == cap["candidate_metadata_work_actual_counter_upper_bound_units"]
        )
        assert (
            cap["candidate_metadata_work_remaining_units"]
            == 8388608 - cap["candidate_metadata_work_reserved_units"]
        )
    assert state["file_stage_attempted"] is True


def test_runtime_read_later_global_ambiguity_discards_only_new_payload_and_keeps_work(tmp_path):
    from tests.integration.utils import codex_handoff as observer

    _, resources = resources_for(tmp_path)
    state, broad, member = (
        observer._plugin_runtime_key_state(),
        observer._plugin_runtime_symbol_state(),
        observer._plugin_runtime_member_state(),
    )
    path, limit, _, _ = write_read_archive(resources)
    first = observer._plugin_source_references(
        resources,
        path,
        limit,
        key_state=state,
        runtime_state=broad,
        member_state=member,
        runtime_context_policy="read-v1",
    )
    cap = first["runtime_symbol_key_getter_read_capture"]
    spent, reserved = cap["range_returned_bytes"], cap["candidate_metadata_work_reserved_units"]
    assert cap["captured_count"] == 1
    other = resources / "second.asar"
    other.write_bytes(path.read_bytes())
    second = observer._plugin_source_references(
        resources,
        other,
        limit,
        key_state=state,
        runtime_state=broad,
        member_state=member,
        runtime_context_policy="read-v1",
    )
    assert first["runtime_symbol_key_getter_read_observations"] == []
    assert cap["captured_count"] == 0 and cap["ambiguous"] is True
    assert cap["range_returned_bytes"] == cap["context_bytes_read"] == spent
    assert cap["candidate_metadata_work_reserved_units"] == reserved
    assert cap["candidate_entry"] is cap["key_span_start"] is cap["inline_table_span_start"] is None
    assert cap["inline_table_local_association_proven"] is False
    assert second["runtime_symbol_key_getter_read_capture"]["range_read_calls"] == 0
    report = {
        "sources": [first, second],
        "runtime_symbol_member_capture": {"coverage_complete": False},
    }
    summary = observer._plugin_runtime_key_summary(
        report, broad, member, state, runtime_context_policy="read-v1"
    )
    assert summary["reason"] == "global_entry_ambiguity"
    assert summary["range_read_calls"] == summary["runtime_context_read_attempts"] == 1
    assert summary["context_bytes_read"] == summary["range_returned_bytes"] == spent
    assert summary["candidate_metadata_work_reserved_units"] == reserved
    assert summary["candidate_metadata_work_remaining_units"] == 8388608 - reserved
    assert all(
        s["runtime_symbol_key_getter_read_capture"]["candidate_metadata_work_remaining_units"]
        == 8388608 - reserved
        for s in report["sources"]
    )


def test_runtime_read_same_open_fd_only_one_map_and_no_host_identity_serialization(
    tmp_path, monkeypatch
):
    from tests.integration.utils import codex_handoff as observer

    _, resources = resources_for(tmp_path)
    path, limit, _, _ = write_read_archive(resources)
    with monkeypatch.context() as boundary:
        calls = observe_read_boundary(boundary, path)
        source = observer._plugin_source_references(
            resources, path, limit, runtime_context_policy="read-v1"
        )
    cap = source["runtime_symbol_key_getter_read_capture"]
    assert calls["opens"] == calls["maps"] == calls["seeks"] == calls["reads"] == 1
    assert calls["stats"] == 3
    assert cap["range_pre_fstat_calls"] == cap["range_post_fstat_calls"] == 1
    text = json.dumps(source)
    assert str(path) not in text and str(tmp_path) not in text
    for field in (
        "fd",
        "st_dev",
        "st_ino",
        "st_mtime_ns",
        "st_ctime_ns",
        "range_binding",
        "validated_entries",
    ):
        assert f'"{field}"' not in text
    assert source["asar_preflight"]["json_parse_attempted"] is True
    assert cap["status"] == "unresolved"
    assert all(
        cap[key] is False
        for key in (
            "lexical_context_verified",
            "runtime_binding_established",
            "mapping_resolved",
            "definitions_resolved",
        )
    )


def test_runtime_read_empty_candidate_retains_original_empty_entry_refusal(tmp_path):
    _, cap, _, _ = run_read_source(tmp_path, b"")
    assert cap["reason"] == "candidate_entry_empty"
    assert cap["runtime_context_read_attempts"] == cap["range_requested_bytes"] == 0


def test_runtime_read_missing_resources_fixed_defaults_marker_and_old_family_absence(tmp_path):
    report = bundled_plugin_lifecycle(tmp_path / "missing", runtime_context_policy="read-v1")
    cap = report["runtime_symbol_key_getter_read_capture"]
    assert len(cap) == 187 and len(cap["range_limits"]) == 14
    assert cap["range_binding_available"] is None
    assert (
        cap["range_requested_bytes"]
        == cap["range_returned_bytes"]
        == cap["range_runtime_bytes_reserved"]
        == 0
    )
    assert cap["range_read_complete"] is cap["range_utf8_lossless"] is None
    assert cap["candidate_full_range_mapped"] is None
    assert report["runtime_context_selection"]["file_context"] == "not_requested"
    assert "runtime_symbol_key_getter_file_capture" not in report
    assert (
        report["runtime_context_selection"]["source_io_policy"]
        == "same_open_fd_wholly_outside_prefix_v1"
    )


@pytest.mark.parametrize(
    "policy", ["READ-v1", "read-v2", "untrusted-range"], ids=["case", "version", "unknown"]
)
def test_runtime_read_invalid_policy_raises_before_io_without_echo(tmp_path, monkeypatch, policy):
    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected I/O")

    monkeypatch.setattr(Path, "open", forbidden)
    with pytest.raises(ValueError, match="^Unsupported runtime context policy$"):
        bundled_plugin_lifecycle(tmp_path, runtime_context_policy=policy)


@pytest.mark.parametrize(
    "kind",
    ["missing", "unpacked", "link", "nonjs"],
    ids=["missing", "unpacked", "linked", "non-js"],
)
def test_runtime_read_exact_candidate_path_never_falls_back_to_excluded_entries(tmp_path, kind):
    source, cap, _, _ = run_read_source(tmp_path, target_kind=kind)
    assert cap["reason"] == "candidate_path_absent_in_validated_packed_js_entries"
    assert cap["candidate_lookup_complete"] is True and cap["candidate_path_match_count"] == 0
    assert cap["candidate_owner_lookup_performed"] is False
    assert cap["range_read_calls"] == cap["runtime_context_read_attempts"] == 0
    assert cap["candidate_metadata_work_reserved_units"] > 0
    assert source["runtime_symbol_key_getter_read_observations"] == []


@pytest.mark.parametrize("count", [1, 2], ids=["one-owner-alias", "two-owner-aliases"])
def test_runtime_read_owner_logical_aliases_refuse_before_new_probe_or_io(tmp_path, count):
    _, cap, _, _ = run_read_source(tmp_path, owner_aliases=count)
    assert cap["reason"] == "ambiguous_entry_range"
    assert cap["probe_performed"] is False and cap["range_binding_available"] is None
    assert cap["range_read_calls"] == cap["candidate_metadata_work_reserved_units"] == 0


def test_runtime_read_entire_raw_entry_range_required_even_when_first_window_would_fit(tmp_path):
    source, cap, _, _ = run_read_source(tmp_path, b"x" * 32768, declared_size=70000)
    assert source["asar_header"]["status"] != "validated"
    assert cap["runtime_context_read_attempts"] == cap["range_read_calls"] == 0
    assert cap["candidate_entry"] is None


@pytest.mark.parametrize("over", [0, 1], ids=["exact-remaining-work", "one-unit-over"])
def test_runtime_read_feasible_metadata_work_preflight_before_lookup_and_io(tmp_path, over):
    from tests.integration.utils import codex_handoff as observer

    contents, target = file_contents()
    work = len(contents) * (len(target) + 2)
    state = observer._plugin_runtime_key_state()
    state["file_metadata_reserved_units"] = 8388608 - work + over
    source, cap, _, _ = run_read_source(tmp_path, state=state)
    assert cap["candidate_metadata_prospective_work_units"] == work
    assert cap["candidate_metadata_work_cap_fits"] is (not over)
    assert cap["captured_count"] == int(not over)
    if over:
        assert (
            cap["candidate_metadata_work_reserved_units"]
            == cap["candidate_index_entries_seen"]
            == 0
        )
        assert cap["candidate_path_constructed"] is False
        assert cap["range_requested_bytes"] == cap["range_pre_fstat_calls"] == 0
        reserved = state["file_metadata_reserved_units"]
        observer._plugin_runtime_file_prepare(
            b"", None, (), cap, state, return_candidate_for_range=True
        )
        assert cap["candidate_failure_kind"] == "candidate_metadata_lookup_incomplete"
        assert state["file_metadata_reserved_units"] == reserved
        assert source["runtime_symbol_key_getter_read_observations"] == []
    else:
        assert state["file_metadata_reserved_units"] == 8388608
        assert cap["candidate_metadata_work_remaining_units"] == 0


def test_runtime_read_missing_private_binding_cannot_reopen_or_invent_descriptor():
    from tests.integration.utils import codex_handoff as observer

    capture = observer._plugin_runtime_context_capture("read-v1")
    source = {
        "runtime_symbol_key_getter_read_capture": capture,
        "runtime_symbol_key_getter_read_observations": [],
    }
    observer._plugin_runtime_read_observe(b"", {}, (), source, observer._plugin_runtime_key_state())
    assert capture["reason"] == "candidate_range_binding_unavailable"
    assert capture["range_binding_available"] is False
    assert capture["candidate_provenance_discarded"] is True
    assert capture["range_read_calls"] == capture["range_pre_fstat_calls"] == 0


def test_runtime_read_mode_keeps_sixteen_source_cap_without_seventeenth_open(tmp_path, monkeypatch):
    bundle, resources = resources_for(tmp_path)
    for i in range(17):
        write_file_archive(resources, file_contents()[0], filename=f"{i:02}.asar")
    forbidden = resources / "16.asar"
    original = Path.open

    def opened(path, *args, **kwargs):
        assert path != forbidden
        return original(path, *args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(Path, "open", opened)
        report = bundled_plugin_lifecycle(bundle, runtime_context_policy="read-v1")
    assert len(report["sources"]) == 16 and report["source_limit_reached"] is True
    assert report["runtime_symbol_key_getter_read_capture"]["range_read_calls"] == 0


def test_runtime_read_different_path_ctime_stable_fd_metadata_captures(tmp_path, monkeypatch):
    from tests.integration.utils import codex_handoff as observer

    _, resources = resources_for(tmp_path)
    path, limit, start, _ = write_read_archive(resources)
    with monkeypatch.context() as boundary:
        calls = observe_read_boundary(boundary, path, time_model="common-birthtime")
        source = observer._plugin_source_references(
            resources, path, limit, runtime_context_policy="read-v1"
        )
    cap = source["runtime_symbol_key_getter_read_capture"]
    assert cap["reason"] == "captured_unresolved"
    [obs] = source["runtime_symbol_key_getter_read_observations"]
    assert obs["context"] == "export const syntheticRange=1;"
    assert obs["context_start"] == start
    assert calls["stats"] == 3 and calls["reads"] == calls["seeks"] == 1
    assert cap["range_snapshot_field_comparisons"] == 15
    assert cap["range_regular_file_checks"] == 3
    assert cap["range_initial_snapshot_matches"] is True
    assert cap["range_pre_snapshot_matches"] is cap["range_post_snapshot_matches"] is True
    assert cap["runtime_context_read_attempts"] == 1
    assert cap["range_requested_bytes"] == cap["range_returned_bytes"] == len(obs["context"])


@pytest.mark.parametrize(
    "actual_birth,baseline_birth,actual_ctime,baseline_ctime,expected,checks",
    [
        (10, 10, 20, 21, True, 5),
        (10, 11, 20, 20, False, 5),
        ("absent", "absent", 20, 20, True, 5),
        ("absent", "absent", 20, 21, False, 5),
        (10, "absent", 20, 20, False, 4),
        ("absent", 10, 20, 20, False, 4),
        (None, 10, 20, 20, False, 4),
        (10, True, 20, 20, False, 4),
    ],
    ids=[
        "common-birth",
        "birth-mismatch",
        "common-ctime",
        "ctime-mismatch",
        "actual-only",
        "baseline-only",
        "invalid-birth",
        "boolean-birth",
    ],
)
def test_runtime_read_initial_comparable_time_basis_is_strict(
    actual_birth, baseline_birth, actual_ctime, baseline_ctime, expected, checks
):
    from types import SimpleNamespace

    from tests.integration.utils import codex_handoff as observer

    queries = []

    class StatView(SimpleNamespace):
        def __getattribute__(self, name):
            if name == "st_birthtime_ns":
                queries.append(name)
            return super().__getattribute__(name)

    def model(birth, ctime):
        values = {
            "st_dev": 1,
            "st_ino": 2,
            "st_size": 3,
            "st_mtime_ns": 4,
            "st_ctime_ns": ctime,
            "st_mode": 0o100600,
        }
        if birth != "absent":
            values["st_birthtime_ns"] = birth
        return StatView(**values)

    capture = observer._plugin_runtime_context_capture("read-v1")
    actual, baseline = model(actual_birth, actual_ctime), model(baseline_birth, baseline_ctime)
    assert observer._plugin_runtime_read_initial_snapshot(actual, baseline, capture) is expected
    assert capture["range_snapshot_field_comparisons"] == checks
    assert capture["range_regular_file_checks"] == 1
    assert len(queries) == 2
    assert capture["range_failure_kind"] == (
        "candidate_range_initial_time_fields_incomparable" if checks == 4 else None
    )
    assert capture["range_pre_fstat_calls"] == capture["range_read_calls"] == 0


@pytest.mark.parametrize(
    "field",
    ["st_dev", "st_ino", "st_size", "st_mtime_ns", "st_mode"],
    ids=["device", "inode", "size", "mtime", "regular"],
)
def test_runtime_read_initial_identity_mtime_and_type_changes_fail_closed(field):
    from types import SimpleNamespace

    from tests.integration.utils import codex_handoff as observer

    values = {
        "st_dev": 1,
        "st_ino": 2,
        "st_size": 3,
        "st_mtime_ns": 4,
        "st_ctime_ns": 5,
        "st_birthtime_ns": 6,
        "st_mode": 0o100600,
    }
    baseline = SimpleNamespace(**values)
    values[field] = 0o040755 if field == "st_mode" else values[field] + 1
    actual = SimpleNamespace(**values)
    capture = observer._plugin_runtime_context_capture("read-v1")
    assert observer._plugin_runtime_read_initial_snapshot(actual, baseline, capture) is False
    assert capture["range_snapshot_field_comparisons"] == 5
    assert capture["range_regular_file_checks"] == 1
    assert capture["range_failure_kind"] is None
    assert capture["runtime_context_read_attempts"] == 0


def test_runtime_read_common_birthtime_change_refuses_before_io(tmp_path, monkeypatch):
    from tests.integration.utils import codex_handoff as observer

    _, resources = resources_for(tmp_path)
    path, limit, _, _ = write_read_archive(resources)
    with monkeypatch.context() as boundary:
        calls = observe_read_boundary(
            boundary, path, time_model="common-birthtime", change="st_birthtime_ns", phase=1
        )
        source = observer._plugin_source_references(
            resources, path, limit, runtime_context_policy="read-v1"
        )
    capture = source["runtime_symbol_key_getter_read_capture"]
    assert capture["reason"] == "candidate_range_initial_source_changed"
    assert calls["stats"] == 1 and calls["reads"] == calls["seeks"] == 0
    assert capture["range_snapshot_field_comparisons"] == 5
    assert capture["range_regular_file_checks"] == 1
    assert capture["runtime_context_read_attempts"] == capture["range_runtime_bytes_reserved"] == 0
    assert capture["candidate_metadata_preflight_performed"] is False
    assert source["runtime_symbol_key_getter_read_observations"] == []
