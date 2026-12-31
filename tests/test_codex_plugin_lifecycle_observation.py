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
