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
