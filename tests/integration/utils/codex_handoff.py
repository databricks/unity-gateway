"""Read-only evidence for the pinned app's executable selection and child processes."""

import json
import mmap
import os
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
_PLUGIN_RPC_ANCHORS = ("plugin/install", "plugin/installed")
_PLUGIN_RPC_LITERAL = re.compile(
    rb"(?<!\\)(?P<quote>['\"])(?P<method>plugin/(?:installed|install))(?P=quote)"
)
_PLUGIN_SOURCE_LIMIT = 16
_PLUGIN_REFERENCE_LIMIT = 16
_PLUGIN_BYTE_LIMIT = 256 * 1024 * 1024
_PLUGIN_CONTEXT_SIDE = 16 * 1024
_PLUGIN_DISCOVERY_LIMIT = 20_000
_PLUGIN_MODULES = ("P27Z", "fGFs")
_PLUGIN_MODULE_DEFINITION = re.compile(rb"(?<=[{},])(?P<module>P27Z|fGFs)\(e,t,n\)\{")
_PLUGIN_MODULE_CONTEXT_AFTER = 32 * 1024


_PLUGIN_CHUNK_KEY = re.compile(
    rb"[{,][ \t\r\n]{0,64}(?P<key>525659|'525659'|\"525659\")[ \t\r\n]{0,64}:"
)
_PLUGIN_ASAR_HEADER_LIMIT = 8 * 1024 * 1024
_PLUGIN_ASAR_NODE_LIMIT = 262_144
_PLUGIN_ASAR_DEPTH_LIMIT = 64
_PLUGIN_ASAR_PATH_LIMIT = 4096
_PLUGIN_ASAR_SAFE_INTEGER = (1 << 53) - 1
_PLUGIN_ASAR_DIAGNOSTIC_VISIT_LIMIT = 8 * 1024 * 1024
_PLUGIN_ENTRY_PREFIX_LIMIT = 32 * 1024
_PLUGIN_ENTRY_SELECTOR = re.compile(
    rb"n\.e\(525659\)\.then\(n\.bind\(n,(?P<quote>['\"])P27Z(?P=quote)\)\)"
)
_PLUGIN_RUNTIME_SYMBOL = re.compile(rb"__rspack_esm_ids")
_PLUGIN_RUNTIME_PRODUCER = b"export const "
_PLUGIN_RUNTIME_CONTEXT_LIMIT = 32 * 1024
_PLUGIN_RUNTIME_GETTER_TOKEN = re.compile(rb"p\.u")
_PLUGIN_RUNTIME_GETTER_PREFIX = b'p.u=e=>"assets/async/"+e+"."+({'
_PLUGIN_RUNTIME_GETTER_LOOKUP = re.compile(rb"\}\)\[e\]")
_PLUGIN_RUNTIME_CSS_CONTINUATION = b'+".css"'
_PLUGIN_RUNTIME_PAIR_SEGMENT_LIMIT = 16 * 1024
_PLUGIN_RUNTIME_JS_CONTINUATION = b'+".js"'
_PLUGIN_RUNTIME_FILE_WORK_LIMIT = 8_388_608
_PLUGIN_RUNTIME_FILE_PARTS = ("assets/async/", "525659", ".", ".js")


def _plugin_runtime_symbol_capture() -> dict:
    return {
        "status": "unresolved",
        "symbol": "__rspack_esm_ids",
        "search_scope": "validated_packed_js_mapped_ranges",
        "symbol_count": None,
        "producer_prefix_count": None,
        "candidate_count": None,
        "candidate_logical_entries": None,
        "logical_js_entries": None,
        "physical_ranges": None,
        "ranges_searched": 0,
        "bytes_searched": 0,
        "boundary_omitted_count": 0,
        "scan_performed": False,
        "coverage_complete": False,
        "captured_count": 0,
        "context_bytes_read": 0,
        "context_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
        "context_side_limit_bytes": _PLUGIN_CONTEXT_SIDE,
        "ambiguous": False,
        "budget_omitted": False,
        "truncated": True,
        "reason": "not_scanned",
        "lexical_context_verified": False,
        "runtime_binding_established": False,
        "mapping_resolved": False,
        "definitions_resolved": False,
    }


def _plugin_runtime_symbol_state() -> dict:
    return {"candidate_count": 0, "context_bytes_read": 0, "provisional": None}


def _plugin_runtime_symbol_discard(state: dict) -> None:
    previous = state["provisional"]
    if previous is not None:
        previous["runtime_symbol_observations"].clear()
        previous["runtime_symbol_capture"].update(
            captured_count=0, reason="global_ambiguity", ambiguous=True, truncated=True
        )
        state["provisional"] = None


def _plugin_runtime_symbol_observe(
    data: bytes | mmap.mmap,
    entries: list | None,
    slots: int,
    source: dict,
    state: dict | None,
    *,
    member_index: dict | None = None,
    key_index: dict | None = None,
) -> None:
    state = _plugin_runtime_symbol_state() if state is None else state
    capture = source["runtime_symbol_capture"]
    if entries is None:
        capture["reason"] = (
            "not_applicable"
            if source["asar_header"]["status"] == "not_applicable"
            else "unvalidated_index"
        )
        return
    ranges = {}
    for entry in entries:
        interval = entry[1], entry[2]
        if interval[0] == interval[1]:
            continue
        owners, _unique = ranges.get(interval, (0, None))
        ranges[interval] = (owners + 1, entry if owners == 0 else None)
    symbols = producers = candidates = omitted = searched = bytes_searched = 0
    candidate = None
    member_count = member_physical = member_logical = 0
    member_candidate = None
    key_count = key_physical = key_logical = key_ranges = key_bytes = 0
    key_candidate = None
    complete = True
    for (entry_start, entry_end), (owners, entry) in ranges.items():
        end = min(entry_end, len(data))
        complete = complete and entry_end <= len(data)
        if entry_start >= end:
            continue
        searched += 1
        bytes_searched += end - entry_start
        range_members = 0
        key_member_start = key_member_end = None
        for match in _PLUGIN_RUNTIME_SYMBOL.finditer(data, entry_start, end):
            start, stop = match.span()
            if start > entry_start and (
                65 <= data[start - 1] <= 90
                or 97 <= data[start - 1] <= 122
                or 48 <= data[start - 1] <= 57
                or data[start - 1] in (36, 95)
            ):
                continue
            if stop < entry_end:
                if stop == end:
                    omitted += 1
                    continue
                if (
                    65 <= data[stop] <= 90
                    or 97 <= data[stop] <= 122
                    or 48 <= data[stop] <= 57
                    or data[stop] in (36, 95)
                ):
                    continue
            symbols += 1
            if (
                start == entry_start + len(_PLUGIN_RUNTIME_PRODUCER)
                and memoryview(data)[entry_start:start] == _PLUGIN_RUNTIME_PRODUCER
            ):
                producers += 1
                continue
            candidates += 1
            candidate = (owners, entry, start) if candidates == 1 else None
            if start > entry_start and data[start - 1] == 46:
                member_count += 1
                if not range_members:
                    member_physical += 1
                    member_logical += owners
                    member_candidate = (
                        (entry, start - 1, stop) if member_physical == 1 and owners == 1 else None
                    )
                elif member_candidate is not None:
                    member_candidate = (entry, member_candidate[1], stop)
                key_member_start = start - 1 if not range_members else key_member_start
                key_member_end = stop
                range_members += 1
        if range_members and key_index is not None:
            key_ranges += 1
            key_bytes += end - entry_start
            range_keys = 0
            key_start = key_end = None
            for key_match in _PLUGIN_CHUNK_KEY.finditer(data, entry_start, end):
                if not range_keys:
                    key_start = key_match.start("key")
                key_end = key_match.end("key")
                range_keys += 1
            key_count += range_keys
            if range_keys:
                key_physical += 1
                key_logical += owners
                key_candidate = (
                    (entry, key_start, key_end, range_members, key_member_start, key_member_end)
                    if key_physical == 1 and owners == 1
                    else None
                )
    if key_index is not None:
        key_index.update(
            scan_performed=True,
            key_occurrence_count=key_count,
            physical_candidate_entries=key_physical,
            logical_candidate_entries=key_logical,
            ranges_searched=key_ranges,
            bytes_searched=key_bytes,
            candidate=key_candidate,
            coverage_complete=complete and not omitted,
        )
    if member_index is not None:
        member_index.update(
            scan_performed=True,
            dot_member_occurrence_count=member_count,
            physical_candidate_entries=member_physical,
            logical_candidate_entries=member_logical,
            candidate=member_candidate,
            coverage_complete=complete and not omitted,
        )
    capture.update(
        symbol_count=symbols,
        producer_prefix_count=producers,
        candidate_count=candidates,
        candidate_logical_entries=candidate[0] if candidate is not None else None,
        logical_js_entries=len(entries),
        physical_ranges=len(ranges),
        ranges_searched=searched,
        bytes_searched=bytes_searched,
        boundary_omitted_count=omitted,
        scan_performed=True,
        coverage_complete=complete and not omitted,
        truncated=not complete or bool(omitted) or bool(candidates),
    )
    state["candidate_count"] += candidates
    if state["candidate_count"] > 1:
        capture.update(reason="global_ambiguity", ambiguous=True)
        _plugin_runtime_symbol_discard(state)
        return
    if candidate is None:
        capture["reason"] = (
            "identifier_boundary_unavailable" if omitted else "absent_in_scanned_ranges"
        )
        return
    owners, entry, offset = candidate
    if owners != 1:
        capture.update(reason="ambiguous_entry_range", ambiguous=True)
        return
    if slots <= 0:
        capture.update(reason="observation_budget", budget_omitted=True)
        return
    if state["context_bytes_read"]:
        capture["reason"] = "context_already_read"
        return
    name, entry_start, entry_end = entry
    start = max(entry_start, offset - _PLUGIN_CONTEXT_SIDE)
    end = min(
        entry_end,
        len(data),
        offset + len("__rspack_esm_ids") + _PLUGIN_CONTEXT_SIDE,
        start + _PLUGIN_RUNTIME_CONTEXT_LIMIT,
    )
    capture["context_bytes_read"] = end - start
    state["context_bytes_read"] += end - start
    try:
        context = str(memoryview(data)[start:end], "utf-8")
    except UnicodeError:
        capture["reason"] = "context_utf8_unavailable"
        return
    source["runtime_symbol_observations"].append(
        {
            "status": "unresolved",
            "reference_kind": "public_runtime_symbol_candidate",
            "candidate_kind": "other_symbol_occurrence",
            "symbol": "__rspack_esm_ids",
            "offset": offset,
            "symbol_bytes": len("__rspack_esm_ids"),
            "entry": {
                "status": "packed_js",
                "relative_path": name,
                "offset": entry_start,
                "size": entry_end - entry_start,
            },
            "context_start": start,
            "context_bytes": end - start,
            "context_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
            "context": context,
            "context_truncated": start > entry_start or end < entry_end,
            "context_utf8_lossless": True,
            "lexical_context_verified": False,
            "runtime_binding_established": False,
            "mapping_resolved": False,
            "definitions_resolved": False,
        }
    )
    capture.update(
        captured_count=1,
        reason="captured_unresolved",
        truncated=not capture["coverage_complete"] or start > entry_start or end < entry_end,
    )
    state["provisional"] = source


def _plugin_runtime_symbol_summary(report: dict, state: dict) -> dict:
    capture = _plugin_runtime_symbol_capture()
    sources = [source["runtime_symbol_capture"] for source in report["sources"]]
    scanned = [source for source in sources if source["scan_performed"]]
    candidates = [source for source in scanned if source["candidate_count"]]
    count = state["candidate_count"]
    captured = sum(source["captured_count"] for source in sources)
    complete = bool(
        bool(sources)
        and report["resource_status"] == "available"
        and not report["source_limit_reached"]
        and not report["discovery_truncated"]
        and not report["linked_entries_skipped"]
        and not report["discovery_errors"]
        and len(scanned) == len(sources)
        and all(source["coverage_complete"] for source in scanned)
    )
    for name in ("symbol_count", "producer_prefix_count", "logical_js_entries", "physical_ranges"):
        capture[name] = sum(source[name] for source in scanned) if scanned else None
    for name in ("ranges_searched", "bytes_searched", "boundary_omitted_count"):
        capture[name] = sum(source[name] for source in scanned)
    capture.update(
        candidate_count=count if scanned else None,
        candidate_logical_entries=candidates[0]["candidate_logical_entries"]
        if count == 1
        else None,
        scan_performed=bool(scanned),
        coverage_complete=complete,
        captured_count=captured,
        context_bytes_read=state["context_bytes_read"],
        ambiguous=count > 1 or any(source["ambiguous"] for source in sources),
        budget_omitted=any(source["budget_omitted"] for source in sources),
        truncated=not complete or any(source["truncated"] for source in scanned),
        reason="global_ambiguity"
        if count > 1
        else "captured_unresolved"
        if captured
        else candidates[0]["reason"]
        if candidates
        else "identifier_boundary_unavailable"
        if any(source["boundary_omitted_count"] for source in scanned)
        else "absent_in_scanned_ranges"
        if scanned
        else "not_scanned",
    )
    return capture


def _plugin_runtime_member_capture() -> dict:
    return {
        "status": "unresolved",
        "query_kind": "immediate_dot_member_shape",
        "search_scope": "accepted_runtime_symbol_matches",
        "dot_member_occurrence_count": None,
        "physical_candidate_entries": None,
        "logical_candidate_entries": None,
        "span_start": None,
        "span_end": None,
        "scan_performed": False,
        "coverage_complete": False,
        "captured_count": 0,
        "context_bytes_read": 0,
        "shared_runtime_context_bytes_read": 0,
        "context_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
        "context_side_limit_bytes": _PLUGIN_CONTEXT_SIDE,
        "ambiguous": False,
        "budget_omitted": False,
        "truncated": True,
        "reason": "not_scanned",
        "lexical_context_verified": False,
        "runtime_binding_established": False,
        "mapping_resolved": False,
        "definitions_resolved": False,
    }


def _plugin_runtime_member_state() -> dict:
    return {
        "dot_member_occurrence_count": 0,
        "physical_candidate_entries": 0,
        "logical_candidate_entries": 0,
        "context_bytes_read": 0,
        "candidate_source": None,
    }


def _plugin_runtime_member_discard(state: dict, reason: str) -> None:
    previous = state["candidate_source"]
    if previous is not None:
        previous["runtime_symbol_member_observations"].clear()
        previous["runtime_symbol_member_capture"].update(
            captured_count=0,
            span_start=None,
            span_end=None,
            reason=reason,
            ambiguous=True,
            truncated=True,
        )
    state["candidate_source"] = None


def _plugin_runtime_member_observe(
    data: bytes | mmap.mmap,
    index: dict,
    slots: int,
    source: dict,
    broad_state: dict,
    state: dict | None,
) -> None:
    state = _plugin_runtime_member_state() if state is None else state
    capture = source["runtime_symbol_member_capture"]
    capture["shared_runtime_context_bytes_read"] = source["runtime_symbol_capture"][
        "context_bytes_read"
    ]
    if not index.get("scan_performed"):
        capture["reason"] = source["runtime_symbol_capture"]["reason"]
        return
    for key in (
        "dot_member_occurrence_count",
        "physical_candidate_entries",
        "logical_candidate_entries",
    ):
        capture[key] = index[key]
        state[key] += index[key]
    capture.update(scan_performed=True, coverage_complete=index["coverage_complete"])
    if state["physical_candidate_entries"] > 1 or state["logical_candidate_entries"] > 1:
        reason = (
            "global_entry_ambiguity"
            if state["physical_candidate_entries"] > 1
            else "ambiguous_entry_range"
        )
        capture.update(reason=reason, ambiguous=True)
        _plugin_runtime_member_discard(state, reason)
        return
    candidate = index["candidate"]
    if candidate is None:
        previous = state["candidate_source"]
        if (
            previous is not None
            and previous["runtime_symbol_member_capture"]["reason"] == "broad_ambiguity_required"
            and broad_state["candidate_count"] > 1
            and not broad_state["context_bytes_read"]
        ):
            previous["runtime_symbol_member_capture"]["reason"] = "candidate_map_unavailable"
        capture.update(
            reason="no_member_match_in_scanned_ranges",
            truncated=not index["coverage_complete"],
        )
        return
    state["candidate_source"] = source
    entry, span_start, span_end = candidate
    capture.update(span_start=span_start, span_end=span_end)
    span = span_end - span_start
    if span > _PLUGIN_RUNTIME_CONTEXT_LIMIT:
        capture["reason"] = "span_limit"
        return
    if broad_state["context_bytes_read"] or state["context_bytes_read"]:
        capture["reason"] = "runtime_window_already_read"
        return
    if broad_state["candidate_count"] <= 1:
        capture["reason"] = "broad_ambiguity_required"
        return
    if slots <= 0:
        capture.update(reason="observation_budget", budget_omitted=True)
        return
    name, entry_start, entry_end = entry
    remaining = _PLUGIN_RUNTIME_CONTEXT_LIMIT - span
    before = min(_PLUGIN_CONTEXT_SIDE, remaining // 2)
    after = min(_PLUGIN_CONTEXT_SIDE, remaining - before)
    start = max(entry_start, span_start - before)
    end = min(entry_end, len(data), span_end + after)
    capture["context_bytes_read"] = end - start
    capture["shared_runtime_context_bytes_read"] += end - start
    state["context_bytes_read"] += end - start
    try:
        context = str(memoryview(data)[start:end], "utf-8")
    except UnicodeError:
        capture["reason"] = "context_utf8_unavailable"
        return
    source["runtime_symbol_member_observations"].append(
        {
            "status": "unresolved",
            "reference_kind": "public_runtime_dot_member_candidate",
            "symbol": "__rspack_esm_ids",
            "dot_member_occurrence_count": index["dot_member_occurrence_count"],
            "span_start": span_start,
            "span_end": span_end,
            "entry": {
                "status": "packed_js",
                "relative_path": name,
                "offset": entry_start,
                "size": entry_end - entry_start,
            },
            "context_start": start,
            "context_bytes": end - start,
            "context_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
            "context": context,
            "context_truncated": start > entry_start or end < entry_end,
            "context_utf8_lossless": True,
            "lexical_context_verified": False,
            "runtime_binding_established": False,
            "mapping_resolved": False,
            "definitions_resolved": False,
        }
    )
    capture.update(
        captured_count=1,
        reason="captured_unresolved",
        truncated=not index["coverage_complete"] or start > entry_start or end < entry_end,
    )


def _plugin_runtime_member_summary(report: dict, broad_state: dict, state: dict) -> dict:
    capture = _plugin_runtime_member_capture()
    sources = [source["runtime_symbol_member_capture"] for source in report["sources"]]
    scanned = [source for source in sources if source["scan_performed"]]
    for key in (
        "dot_member_occurrence_count",
        "physical_candidate_entries",
        "logical_candidate_entries",
    ):
        capture[key] = state[key] if scanned else None
    previous = state["candidate_source"]
    candidate = previous["runtime_symbol_member_capture"] if previous is not None else None
    physical, logical = state["physical_candidate_entries"], state["logical_candidate_entries"]
    captured = sum(source["captured_count"] for source in sources)
    capture.update(
        scan_performed=bool(scanned),
        coverage_complete=report["runtime_symbol_capture"]["coverage_complete"],
        span_start=candidate["span_start"] if candidate is not None else None,
        span_end=candidate["span_end"] if candidate is not None else None,
        captured_count=captured,
        context_bytes_read=state["context_bytes_read"],
        shared_runtime_context_bytes_read=broad_state["context_bytes_read"]
        + state["context_bytes_read"],
        ambiguous=physical > 1 or logical > 1,
        budget_omitted=any(source["budget_omitted"] for source in sources),
        truncated=not report["runtime_symbol_capture"]["coverage_complete"]
        or any(source["truncated"] for source in scanned),
        reason="global_entry_ambiguity"
        if physical > 1
        else "ambiguous_entry_range"
        if logical > 1
        else "captured_unresolved"
        if captured
        else candidate["reason"]
        if candidate is not None
        else "no_member_match_in_scanned_ranges"
        if scanned
        else "not_scanned",
    )
    return capture


def _plugin_runtime_key_capture() -> dict:
    return {
        "status": "unresolved",
        "query_kind": "member_entry_target_key_cooccurrence",
        "search_scope": "physical_member_candidate_mapped_js_ranges",
        "key_occurrence_count": None,
        "physical_candidate_entries": None,
        "logical_candidate_entries": None,
        "member_occurrence_count": None,
        "key_span_start": None,
        "key_span_end": None,
        "member_span_start": None,
        "member_span_end": None,
        "ranges_searched": 0,
        "bytes_searched": 0,
        "scan_performed": False,
        "coverage_complete": False,
        "captured_count": 0,
        "context_bytes_read": 0,
        "total_runtime_context_bytes_read": 0,
        "context_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
        "context_side_limit_bytes": _PLUGIN_CONTEXT_SIDE,
        "ambiguous": False,
        "budget_omitted": False,
        "truncated": True,
        "reason": "not_scanned",
        "lexical_context_verified": False,
        "runtime_binding_established": False,
        "mapping_resolved": False,
        "definitions_resolved": False,
    }


def _plugin_runtime_key_state() -> dict:
    return {
        "key_occurrence_count": 0,
        "physical_candidate_entries": 0,
        "logical_candidate_entries": 0,
        "context_bytes_read": 0,
        "candidate_source": None,
    }


def _plugin_runtime_context_fields(policy: str) -> tuple[str, str]:
    if policy == "read-v1":
        return (
            "runtime_symbol_key_getter_read_capture",
            "runtime_symbol_key_getter_read_observations",
        )
    if policy == "file-v1":
        return (
            "runtime_symbol_key_getter_file_capture",
            "runtime_symbol_key_getter_file_observations",
        )
    if policy == "map-v1":
        return "runtime_symbol_key_getter_map_capture", "runtime_symbol_key_getter_map_observations"
    if policy == "pair-v1":
        return (
            "runtime_symbol_key_getter_other_pair_capture",
            "runtime_symbol_key_getter_other_pair_observations",
        )
    if policy == "span-v1":
        return (
            "runtime_symbol_key_getter_other_span_capture",
            "runtime_symbol_key_getter_other_span_observations",
        )
    if policy == "tail-v1":
        return (
            "runtime_symbol_key_getter_tail_capture",
            "runtime_symbol_key_getter_tail_observations",
        )
    if policy == "getter-v1":
        return "runtime_symbol_key_getter_capture", "runtime_symbol_key_getter_observations"
    prefix = "runtime_symbol_key_member" if policy == "member-v1" else "runtime_symbol_key"
    return f"{prefix}_capture", f"{prefix}_observations"


def _plugin_runtime_context_capture(policy: str) -> dict:
    capture = _plugin_runtime_key_capture()
    if policy == "read-v1":
        capture.update(
            context_focus="read-v1",
            **_plugin_runtime_getter_capture(),
            **_plugin_runtime_tail_capture(),
            **_plugin_runtime_other_span_capture(),
            **_plugin_runtime_map_capture(),
            **_plugin_runtime_file_capture(),
            **_plugin_runtime_read_capture(),
        )
        capture["candidate_query_kind"] = "conditional_literal_import_map_read_v1"
    if policy == "file-v1":
        capture.update(
            context_focus="file-v1",
            **_plugin_runtime_getter_capture(),
            **_plugin_runtime_tail_capture(),
            **_plugin_runtime_other_span_capture(),
            **_plugin_runtime_map_capture(),
            **_plugin_runtime_file_capture(),
        )
    if policy == "map-v1":
        capture.update(
            context_focus="map-v1",
            **_plugin_runtime_getter_capture(),
            **_plugin_runtime_tail_capture(),
            **_plugin_runtime_other_span_capture(),
            **_plugin_runtime_map_capture(),
        )
    if policy == "pair-v1":
        capture.update(
            context_focus="pair-v1",
            **_plugin_runtime_getter_capture(),
            **_plugin_runtime_tail_capture(),
            **_plugin_runtime_other_span_capture(),
            **_plugin_runtime_pair_capture(),
        )
    if policy == "span-v1":
        capture.update(
            context_focus="span-v1",
            **_plugin_runtime_getter_capture(),
            **_plugin_runtime_tail_capture(),
            **_plugin_runtime_other_span_capture(),
        )
    if policy == "tail-v1":
        capture.update(
            context_focus="tail-v1",
            **_plugin_runtime_getter_capture(),
            **_plugin_runtime_tail_capture(),
        )
    if policy == "getter-v1":
        capture.update(context_focus="getter-v1", **_plugin_runtime_getter_capture())
    if policy == "member-v1":
        capture["context_focus"] = "member-v1"
    return capture


def _plugin_runtime_getter_capture() -> dict:
    return {
        "probe_kind": "exact_p_u_simple_assignment_shape",
        "probe_performed": False,
        "probe_bytes_searched": 0,
        "probe_scan_complete": False,
        "classification_byte_checks": 0,
        "raw_token_match_count": None,
        "rejected_boundary_count": None,
        "token_count": None,
        "simple_assignment_count": None,
        "invocation_count": None,
        "other_shape_count": None,
        "boundary_unclassified_count": None,
        "spacing_limit_count": None,
        "getter_candidate_span_start": None,
        "getter_candidate_span_end": None,
    }


def _plugin_runtime_getter_probe(data: bytes | mmap.mmap, start: int, stop: int) -> dict:
    end = min(stop, len(data))
    raw = rejected = tokens = assignments = invocations = other = unknown = spacing = checks = 0
    candidate_start = candidate_end = None
    identifiers = b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$"
    for match in _PLUGIN_RUNTIME_GETTER_TOKEN.finditer(data, start, end):
        a, z = match.span()
        raw += 1
        if a > start:
            previous = data[a - 1]
            checks += 1
            if previous in identifiers or previous == 46:
                rejected += 1
                continue
        if z == end:
            tokens += 1
            if end < stop:
                unknown += 1
            else:
                other += 1
            continue
        following = data[z]
        checks += 1
        if following in identifiers:
            rejected += 1
            continue
        tokens += 1
        cursor, spaces = z, 0
        while following in (9, 10, 13, 32) and spaces < 64:
            spaces += 1
            cursor += 1
            if cursor == end:
                break
            following = data[cursor]
            checks += 1
        if cursor == end:
            if end < stop:
                unknown += 1
            else:
                other += 1
        elif following in (9, 10, 13, 32):
            spacing += 1
        elif following == 40:
            invocations += 1
        elif following != 61:
            other += 1
        elif cursor + 1 == end and end < stop:
            unknown += 1
        else:
            operator_tail = None
            if cursor + 1 < end:
                operator_tail = data[cursor + 1]
                checks += 1
            if operator_tail in (61, 62):
                other += 1
            else:
                assignments += 1
                candidate_start = a if assignments == 1 else None
                candidate_end = cursor + 1 if assignments == 1 else None
    complete = end == stop
    classified = complete and not unknown and not spacing
    if not classified or assignments != 1:
        candidate_start = candidate_end = None
    return {
        "probe_performed": True,
        "probe_bytes_searched": end - start,
        "probe_scan_complete": complete,
        "classification_byte_checks": checks,
        "raw_token_match_count": raw,
        "rejected_boundary_count": rejected,
        "token_count": tokens,
        "simple_assignment_count": assignments,
        "invocation_count": invocations,
        "other_shape_count": other,
        "boundary_unclassified_count": unknown,
        "spacing_limit_count": spacing,
        "getter_candidate_span_start": candidate_start,
        "getter_candidate_span_end": candidate_end,
        "reason": "probe_partial_or_classification_incomplete"
        if not classified
        else "p_u_token_absent_in_selected_entry"
        if not tokens
        else "simple_assignment_absent_in_selected_entry"
        if not assignments
        else "simple_assignment_ambiguous"
        if assignments > 1
        else "probe_candidate_unresolved",
    }


def _plugin_runtime_tail_capture() -> dict:
    return {
        "lookup_query_kind": "exact_post_opener_e_index_css_continuation_exclusion",
        "prefix_check_performed": False,
        "prefix_byte_checks": 0,
        "prefix_verified": None,
        "prefix_span_start": None,
        "prefix_span_end": None,
        "lookup_scan_performed": False,
        "lookup_scan_start": None,
        "lookup_scan_end": None,
        "lookup_bytes_searched": 0,
        "lookup_scan_complete": None,
        "lookup_raw_token_match_count": None,
        "lookup_known_css_shape_count": None,
        "lookup_other_count": None,
        "lookup_continuation_unclassified_count": None,
        "lookup_classification_byte_checks": 0,
        "lookup_classification_complete": None,
        "lookup_candidate_span_start": None,
        "lookup_candidate_span_end": None,
        "key_span_between_opener_and_lookup": None,
    }


def _plugin_runtime_tail_probe(
    data: bytes | mmap.mmap,
    head: int,
    stop: int,
    key_start: int,
    key_end: int,
    *,
    collect_other_span: bool = False,
    classify_js_shape: bool = False,
) -> dict:
    capture = _plugin_runtime_tail_capture()
    if collect_other_span:
        capture.update(_plugin_runtime_other_span_capture())
    if classify_js_shape:
        capture.update(
            {k: v for k, v in _plugin_runtime_map_capture().items() if k.startswith("js_shape_")}
        )
    capture["prefix_check_performed"] = True
    end = min(stop, len(data))
    for offset, expected in enumerate(_PLUGIN_RUNTIME_GETTER_PREFIX):
        if head + offset >= end:
            capture.update(prefix_verified=False, reason="getter_prefix_unavailable")
            return capture
        capture["prefix_byte_checks"] += 1
        if data[head + offset] != expected:
            capture.update(prefix_verified=False, reason="getter_prefix_mismatch")
            return capture
    start = head + len(_PLUGIN_RUNTIME_GETTER_PREFIX)
    capture.update(prefix_verified=True, prefix_span_start=head, prefix_span_end=start)
    raw = css = other = unknown = checks = 0
    candidate_start = candidate_end = None
    if classify_js_shape:
        js_count = js_unknown = js_checks = 0
        js_start = js_end = None
        capture["js_shape_classification_performed"] = True
    if collect_other_span:
        other_start = other_end = None
    for match in _PLUGIN_RUNTIME_GETTER_LOOKUP.finditer(data, start, end):
        a, z = match.span()
        raw += 1
        for offset, expected in enumerate(_PLUGIN_RUNTIME_CSS_CONTINUATION):
            if z + offset >= end:
                unknown += 1
                break
            checks += 1
            if data[z + offset] != expected:
                other += 1
                candidate_start = a if other == 1 else None
                candidate_end = z if other == 1 else None
                if collect_other_span:
                    other_start = a if other_start is None else min(other_start, a)
                    other_end = z if other_end is None else max(other_end, z)
                if classify_js_shape:
                    for js_offset, js_expected in enumerate(_PLUGIN_RUNTIME_JS_CONTINUATION):
                        if z + js_offset >= end:
                            js_unknown += 1
                            break
                        js_checks += 1
                        if data[z + js_offset] != js_expected:
                            break
                    else:
                        js_count += 1
                        js_start = a if js_count == 1 else None
                        js_end = z + len(_PLUGIN_RUNTIME_JS_CONTINUATION) if js_count == 1 else None
                break
        else:
            css += 1
    complete = end == stop
    classified = complete and not unknown
    order = None
    if classified and other == 1:
        order = start <= key_start and key_end <= candidate_start
    capture.update(
        lookup_scan_performed=True,
        lookup_scan_start=start,
        lookup_scan_end=end,
        lookup_bytes_searched=end - start,
        lookup_scan_complete=complete,
        lookup_raw_token_match_count=raw,
        lookup_known_css_shape_count=css,
        lookup_other_count=other,
        lookup_continuation_unclassified_count=unknown,
        lookup_classification_byte_checks=checks,
        lookup_classification_complete=classified,
        lookup_candidate_span_start=candidate_start if order else None,
        lookup_candidate_span_end=candidate_end if order else None,
        key_span_between_opener_and_lookup=order,
        reason="lookup_scan_or_classification_incomplete"
        if not classified
        else "lookup_token_absent_in_selected_suffix"
        if not raw
        else "lookup_other_absent_in_selected_suffix"
        if not other
        else "lookup_other_ambiguous"
        if other > 1
        else "key_not_between_opener_and_lookup"
        if not order
        else "probe_candidate_unresolved",
    )
    if collect_other_span:
        capture["lookup_other_span_complete"] = classified
        if classified and other:
            span = other_end - other_start
            fits = span <= _PLUGIN_RUNTIME_CONTEXT_LIMIT
            capture.update(
                lookup_other_span_start=other_start,
                lookup_other_span_end=other_end,
                lookup_other_span_bytes=span,
                lookup_other_span_within_limit=fits,
                key_span_before_other_span=start <= key_start and key_end <= other_start,
                reason="probe_candidate_unresolved" if fits else "lookup_other_span_limit",
            )
    if classify_js_shape:
        js_complete = classified and not js_unknown
        capture.update(
            js_shape_count=js_count,
            js_shape_unclassified_count=js_unknown,
            js_shape_byte_checks=js_checks,
            js_shape_inventory_complete=js_complete,
            js_shape_span_start=js_start if js_complete else None,
            js_shape_span_end=js_end if js_complete else None,
        )
    return capture


def _plugin_runtime_other_span_capture() -> dict:
    return {
        "lookup_other_span_start": None,
        "lookup_other_span_end": None,
        "lookup_other_span_bytes": None,
        "lookup_other_span_within_limit": None,
        "key_span_before_other_span": None,
        "lookup_other_span_complete": None,
    }


def _plugin_runtime_file_capture() -> dict:
    return {
        "candidate_query_kind": "conditional_literal_import_map_file_v1",
        "candidate_path_basis": "conditional_ASAR_relative_directory_model_plus_accepted_parent_import_and_verified_getter_literals",
        "candidate_import_prefix": "../",
        "candidate_import_site_reverified": False,
        "candidate_limits": {
            "value_body_bytes": 128,
            "owner_path_utf8_bytes": 4096,
            "candidate_path_utf8_bytes": 4096,
            "packed_js_entry_bound": 262144,
            "metadata_pass_limit": 2,
            "context_bytes": 32768,
            "context_read_attempt_limit": 1,
            "value_class_checks_per_byte": 4,
            "owner_class_checks_per_codepoint": 12,
            "construction_work_factor": 8,
            "metadata_comparison_work_units_report": _PLUGIN_RUNTIME_FILE_WORK_LIMIT,
        },
        "table_owner_entry": None,
        "candidate_value_validation_performed": False,
        "candidate_value_valid": None,
        "candidate_value_body_bytes": None,
        "candidate_value_source_bytes_loaded": 0,
        "candidate_value_byte_checks": 0,
        "owner_path_validation_performed": False,
        "owner_path_codepoints_checked": 0,
        "owner_path_character_checks": 0,
        "candidate_path_constructed": False,
        "candidate_path_utf8_bytes": None,
        "candidate_string_work_upper_bound": 0,
        "candidate_lookup_performed": False,
        "candidate_lookup_complete": None,
        "candidate_index_entries_seen": 0,
        "candidate_path_comparisons": 0,
        "candidate_path_comparison_codepoint_upper_bound": 0,
        "candidate_path_match_count": None,
        "candidate_physical_match_count": None,
        "candidate_owner_lookup_performed": False,
        "candidate_owner_lookup_complete": None,
        "candidate_owner_entries_seen": 0,
        "candidate_range_comparisons": 0,
        "candidate_logical_owner_count": None,
        "candidate_entry": None,
        "candidate_full_range_mapped": None,
        "candidate_context_selection": "entry_start",
        "candidate_context_truncated": None,
        "candidate_association_status": "lexically_conditional_unresolved",
        "candidate_failure_kind": None,
        "candidate_provenance_discarded": False,
        "context_entry_role": "candidate_entry",
        "provenance_entry_role": "table_owner_entry",
        "candidate_metadata_preflight_performed": False,
        "candidate_metadata_preflight_count": 0,
        "candidate_metadata_prospective_entry_count": None,
        "candidate_metadata_prospective_path_codepoints": None,
        "candidate_metadata_prospective_work_units": None,
        "candidate_metadata_work_cap_fits": None,
        "candidate_metadata_work_cap_units": _PLUGIN_RUNTIME_FILE_WORK_LIMIT,
        "candidate_metadata_work_reserved_units": 0,
        "candidate_metadata_work_remaining_units": _PLUGIN_RUNTIME_FILE_WORK_LIMIT,
        "candidate_metadata_work_actual_counter_upper_bound_units": 0,
    }


def _plugin_runtime_read_capture() -> dict:
    return {
        "range_io_policy": "same_open_fd_wholly_outside_prefix_v1",
        "range_limits": {
            "additional_regions_report": 1,
            "requested_bytes_report": 32768,
            "returned_bytes_report": 32768,
            "decode_input_bytes_report": 32768,
            "runtime_pipeline_attempts_report": 1,
            "pre_fstat_calls_report": 1,
            "post_fstat_calls_report": 1,
            "seek_calls_report": 1,
            "read_calls_report": 1,
            "decode_attempts_report": 1,
            "snapshot_field_comparisons_report": 15,
            "regular_file_checks_report": 3,
            "records_per_source": 16,
            "physical_segments_per_source": 16,
        },
        "range_binding_available": None,
        "range_initial_snapshot_matches": None,
        "range_mapped_prefix_bytes": None,
        "range_opened_file_bytes": None,
        "range_wholly_outside_prefix": None,
        "range_full_entry_in_opened_file": None,
        "range_planned_context_start": None,
        "range_planned_context_end": None,
        "range_planned_context_bytes": None,
        "range_runtime_bytes_reserved": 0,
        "range_pre_fstat_calls": 0,
        "range_post_fstat_calls": 0,
        "range_seek_calls": 0,
        "range_read_calls": 0,
        "range_decode_attempts": 0,
        "range_pre_snapshot_matches": None,
        "range_post_snapshot_matches": None,
        "range_seek_offset_matches": None,
        "range_requested_bytes": 0,
        "range_returned_bytes": 0,
        "range_decode_input_bytes": 0,
        "range_decoder_examined_bytes_upper_bound": 0,
        "range_read_complete": None,
        "range_utf8_lossless": None,
        "range_regions_requested": 0,
        "range_regions_returned": 0,
        "range_failure_kind": None,
        "range_source_snapshot_kind": "initial_common_birthtime_else_ctime_fd_ctime_v2",
        "range_snapshot_field_comparisons": 0,
        "range_regular_file_checks": 0,
    }


def _plugin_runtime_read_discard(capture: dict) -> None:
    for field in (
        "member_occurrence_count",
        "key_span_start",
        "key_span_end",
        "member_span_start",
        "member_span_end",
        "getter_candidate_span_start",
        "getter_candidate_span_end",
        "prefix_span_start",
        "prefix_span_end",
        "prefix_verified",
        "lookup_scan_start",
        "lookup_scan_end",
        "lookup_candidate_span_start",
        "lookup_candidate_span_end",
        "key_span_between_opener_and_lookup",
        "lookup_other_span_start",
        "lookup_other_span_end",
        "lookup_other_span_bytes",
        "lookup_other_span_within_limit",
        "key_span_before_other_span",
        "js_shape_span_start",
        "js_shape_span_end",
        "inline_table_span_start",
        "inline_table_span_end",
        "inline_table_span_bytes",
        "inline_table_target_key_span_start",
        "inline_table_target_key_span_end",
        "inline_table_target_value_span_start",
        "inline_table_target_value_span_end",
        "inline_table_failure_offset",
        "inline_table_target_span_matches_existing",
        "table_owner_entry",
        "candidate_entry",
        "candidate_full_range_mapped",
        "candidate_context_truncated",
        "range_initial_snapshot_matches",
        "range_mapped_prefix_bytes",
        "range_opened_file_bytes",
        "range_wholly_outside_prefix",
        "range_full_entry_in_opened_file",
        "range_planned_context_start",
        "range_planned_context_end",
        "range_pre_snapshot_matches",
        "range_post_snapshot_matches",
        "range_seek_offset_matches",
    ):
        capture[field] = None
    capture.update(
        captured_count=0,
        inline_table_local_association_proven=False,
        candidate_provenance_discarded=True,
    )


def _plugin_runtime_read_fail(capture: dict, reason: str, *, discard: bool = False) -> None:
    _plugin_runtime_file_fail(capture, reason)
    capture["range_failure_kind"] = reason
    if discard:
        _plugin_runtime_read_discard(capture)


def _plugin_runtime_read_initial_snapshot(
    actual: os.stat_result, baseline: os.stat_result, capture: dict
) -> bool:
    checks = (
        actual.st_dev == baseline.st_dev,
        actual.st_ino == baseline.st_ino,
        actual.st_size == baseline.st_size,
        actual.st_mtime_ns == baseline.st_mtime_ns,
    )
    capture["range_snapshot_field_comparisons"] += 4
    regular = stat.S_ISREG(actual.st_mode)
    capture["range_regular_file_checks"] += 1
    missing = object()
    actual_birth = getattr(actual, "st_birthtime_ns", missing)
    baseline_birth = getattr(baseline, "st_birthtime_ns", missing)
    mixed = (actual_birth is missing) != (baseline_birth is missing)
    invalid = actual_birth is not missing and not (
        isinstance(actual_birth, int)
        and not isinstance(actual_birth, bool)
        and isinstance(baseline_birth, int)
        and not isinstance(baseline_birth, bool)
    )
    if mixed or invalid:
        capture["range_failure_kind"] = "candidate_range_initial_time_fields_incomparable"
        return False
    time_matches = (
        actual.st_ctime_ns == baseline.st_ctime_ns
        if actual_birth is missing
        else actual_birth == baseline_birth
    )
    capture["range_snapshot_field_comparisons"] += 1
    return all(checks) and time_matches and regular


def _plugin_runtime_read_snapshot(
    actual: os.stat_result, baseline: os.stat_result, capture: dict
) -> bool:
    checks = (
        actual.st_dev == baseline.st_dev,
        actual.st_ino == baseline.st_ino,
        actual.st_size == baseline.st_size,
        actual.st_mtime_ns == baseline.st_mtime_ns,
        actual.st_ctime_ns == baseline.st_ctime_ns,
    )
    capture["range_snapshot_field_comparisons"] += 5
    regular = stat.S_ISREG(actual.st_mode)
    capture["range_regular_file_checks"] += 1
    return all(checks) and regular


def _plugin_runtime_read_observe(
    data: bytes | mmap.mmap, index: dict, owner: tuple, source: dict, state: dict
) -> None:
    capture = source["runtime_symbol_key_getter_read_capture"]
    if state.get("range_attempted"):
        _plugin_runtime_read_fail(capture, "candidate_range_attempt_already_funded")
        return
    binding = index.get("range_binding")
    capture["range_binding_available"] = isinstance(binding, tuple) and len(binding) == 3
    if not capture["range_binding_available"]:
        _plugin_runtime_read_fail(capture, "candidate_range_binding_unavailable", discard=True)
        return
    fd, info, opened = binding
    capture.update(range_mapped_prefix_bytes=len(data), range_opened_file_bytes=opened.st_size)
    capture["range_initial_snapshot_matches"] = _plugin_runtime_read_initial_snapshot(
        opened, info, capture
    )
    if not capture["range_initial_snapshot_matches"]:
        _plugin_runtime_read_fail(
            capture,
            capture["range_failure_kind"] or "candidate_range_initial_source_changed",
            discard=True,
        )
        return
    entry = _plugin_runtime_file_prepare(
        data, index.get("validated_entries"), owner, capture, state, return_candidate_for_range=True
    )
    if entry is None:
        return
    _, start, end = entry
    capture["range_full_entry_in_opened_file"] = 0 <= start < end <= opened.st_size
    capture["range_wholly_outside_prefix"] = start >= len(data)
    if not capture["range_full_entry_in_opened_file"]:
        _plugin_runtime_read_fail(capture, "candidate_range_outside_opened_file")
        return
    if not capture["range_wholly_outside_prefix"]:
        _plugin_runtime_read_fail(
            capture,
            "candidate_range_already_mapped"
            if end <= len(data)
            else "candidate_range_straddles_mapped_prefix",
        )
        return
    length = min(end - start, _PLUGIN_RUNTIME_CONTEXT_LIMIT)
    capture.update(
        range_planned_context_start=start,
        range_planned_context_end=start + length,
        range_planned_context_bytes=length,
        candidate_context_truncated=end - start > length,
    )
    reserved = state.get("range_bytes_reserved", 0)
    if length > _PLUGIN_RUNTIME_CONTEXT_LIMIT - reserved:
        _plugin_runtime_read_fail(capture, "candidate_range_runtime_budget")
        return
    state["range_attempted"] = True
    state["range_bytes_reserved"] = reserved + length
    capture["range_runtime_bytes_reserved"] = length
    capture["runtime_context_read_attempts"] += 1
    capture["range_pre_fstat_calls"] += 1
    try:
        before = os.fstat(fd)
    except OSError:
        _plugin_runtime_read_fail(capture, "candidate_range_pre_stat_error", discard=True)
        return
    capture["range_pre_snapshot_matches"] = _plugin_runtime_read_snapshot(before, opened, capture)
    if not capture["range_pre_snapshot_matches"]:
        _plugin_runtime_read_fail(capture, "candidate_range_pre_source_changed", discard=True)
        return
    capture["range_seek_calls"] += 1
    try:
        position = os.lseek(fd, start, os.SEEK_SET)
    except OSError:
        _plugin_runtime_read_fail(capture, "candidate_range_seek_error", discard=True)
        return
    capture["range_seek_offset_matches"] = position == start
    if not capture["range_seek_offset_matches"]:
        _plugin_runtime_read_fail(capture, "candidate_range_seek_offset_mismatch", discard=True)
        return
    capture["range_read_calls"] += 1
    capture["range_regions_requested"] += 1
    capture["range_requested_bytes"] = length
    try:
        payload = os.read(fd, length)
    except OSError:
        _plugin_runtime_read_fail(capture, "candidate_range_read_error", discard=True)
        return
    received = len(payload)
    capture.update(
        range_returned_bytes=received,
        range_regions_returned=int(received > 0),
        range_read_complete=received == length,
        context_bytes_read=received,
    )
    capture["total_runtime_context_bytes_read"] += received
    state["context_bytes_read"] += received
    capture["range_post_fstat_calls"] += 1
    try:
        after = os.fstat(fd)
    except OSError:
        _plugin_runtime_read_fail(capture, "candidate_range_post_stat_error", discard=True)
        return
    capture["range_post_snapshot_matches"] = _plugin_runtime_read_snapshot(after, opened, capture)
    if not capture["range_post_snapshot_matches"]:
        _plugin_runtime_read_fail(capture, "candidate_range_post_source_changed", discard=True)
        return
    if not capture["range_read_complete"]:
        _plugin_runtime_read_fail(capture, "candidate_range_short_read", discard=True)
        return
    capture.update(
        range_decode_attempts=1,
        range_decode_input_bytes=received,
        range_decoder_examined_bytes_upper_bound=received,
    )
    try:
        context = payload.decode("utf-8")
    except UnicodeError:
        capture["range_utf8_lossless"] = False
        _plugin_runtime_read_fail(capture, "candidate_range_utf8_unavailable", discard=True)
        return
    capture["range_utf8_lossless"] = True
    observation = {
        "status": "unresolved",
        "reference_kind": "public_conditional_inline_map_candidate_same_fd_range",
        "chunk_id": 525659,
        "key_occurrence_count": capture["key_occurrence_count"],
        "key_span_start": capture["key_span_start"],
        "key_span_end": capture["key_span_end"],
        "member_occurrence_count": capture["member_occurrence_count"],
        "member_span_start": capture["member_span_start"],
        "member_span_end": capture["member_span_end"],
        "member_span_in_context": start <= capture["member_span_start"]
        and capture["member_span_end"] <= start + length,
        "entry": _plugin_runtime_file_identity(owner),
        "context_start": start,
        "context_bytes": received,
        "context_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
        "context": context,
        "context_truncated": capture["candidate_context_truncated"],
        "context_utf8_lossless": True,
        "lexical_context_verified": False,
        "runtime_binding_established": False,
        "mapping_resolved": False,
        "definitions_resolved": False,
    }
    observation = _plugin_runtime_file_observation(observation, capture, start, start + length)
    observation["reference_kind"] = "public_conditional_inline_map_candidate_same_fd_range"
    for field in _plugin_runtime_read_capture():
        observation[field] = capture[field]
    source["runtime_symbol_key_getter_read_observations"].append(observation)
    capture.update(
        captured_count=1,
        reason="captured_unresolved",
        truncated=not capture["coverage_complete"] or capture["candidate_context_truncated"],
    )


def _plugin_runtime_read_summary(report: dict, state: dict, capture: dict) -> None:
    key = "runtime_symbol_key_getter_read_capture"
    _plugin_runtime_file_summary(
        report,
        state,
        capture,
        capture_key=key,
        observations_key="runtime_symbol_key_getter_read_observations",
    )
    sources = [source[key] for source in report["sources"]]
    for field in (
        "range_runtime_bytes_reserved",
        "range_pre_fstat_calls",
        "range_post_fstat_calls",
        "range_seek_calls",
        "range_read_calls",
        "range_decode_attempts",
        "range_requested_bytes",
        "range_returned_bytes",
        "range_decode_input_bytes",
        "range_decoder_examined_bytes_upper_bound",
        "range_regions_requested",
        "range_regions_returned",
        "range_snapshot_field_comparisons",
        "range_regular_file_checks",
    ):
        capture[field] = sum(source[field] for source in sources)
    reached = [source for source in sources if source["range_binding_available"] is not None]
    if len(reached) == 1:
        for field in (
            "range_binding_available",
            "range_initial_snapshot_matches",
            "range_mapped_prefix_bytes",
            "range_opened_file_bytes",
            "range_wholly_outside_prefix",
            "range_full_entry_in_opened_file",
            "range_planned_context_start",
            "range_planned_context_end",
            "range_planned_context_bytes",
            "range_pre_snapshot_matches",
            "range_post_snapshot_matches",
            "range_seek_offset_matches",
            "range_read_complete",
            "range_utf8_lossless",
            "range_failure_kind",
        ):
            capture[field] = reached[0][field]


def _plugin_runtime_file_reserve(work: int, state: dict) -> bool:
    reserved = state.get("file_metadata_reserved_units", 0)
    if not 0 <= work <= _PLUGIN_RUNTIME_FILE_WORK_LIMIT - reserved:
        return False
    state["file_metadata_reserved_units"] = reserved + work
    return True


def _plugin_runtime_file_fail(capture: dict, reason: str) -> None:
    capture.update(reason=reason, candidate_failure_kind=reason)


def _plugin_runtime_file_identity(entry: tuple) -> dict:
    name, start, end = entry
    return {"status": "packed_js", "relative_path": name, "offset": start, "size": end - start}


def _plugin_runtime_file_prepare(
    data: bytes | mmap.mmap,
    entries: list | None,
    owner: tuple,
    capture: dict,
    state: dict,
    *,
    return_candidate_for_range: bool = False,
) -> tuple | None:
    if state.get("file_stage_attempted"):
        _plugin_runtime_file_fail(capture, "candidate_metadata_lookup_incomplete")
        return None
    state["file_stage_attempted"] = True
    if entries is None:
        _plugin_runtime_file_fail(capture, "candidate_index_unavailable")
        return None
    limits = capture["candidate_limits"]
    name, owner_start, owner_end = owner
    capture["owner_path_validation_performed"] = True
    if not name or len(name) > limits["owner_path_utf8_bytes"]:
        _plugin_runtime_file_fail(capture, "candidate_owner_path_unsupported")
        return None
    capture["candidate_string_work_upper_bound"] = 8 * (len(name) + 32)
    segment_length = 0
    segment_dots = True
    for char in name:
        code = ord(char)
        capture["owner_path_codepoints_checked"] += 1
        digit_low, digit_high = 48 <= code, code <= 57
        lower_low, lower_high = 97 <= code, code <= 122
        upper_low, upper_high = 65 <= code, code <= 90
        punctuation = (code == 46, code == 95, code == 45, code == 47)
        capture["owner_path_character_checks"] += 10
        if not (
            (digit_low and digit_high)
            or (lower_low and lower_high)
            or (upper_low and upper_high)
            or any(punctuation)
        ):
            _plugin_runtime_file_fail(capture, "candidate_owner_path_unsupported")
            return None
        slash = code == 47
        capture["owner_path_character_checks"] += 1
        if slash:
            if not segment_length or segment_dots and segment_length <= 2:
                _plugin_runtime_file_fail(capture, "candidate_owner_path_unsupported")
                return None
            segment_length, segment_dots = 0, True
        else:
            segment_length += 1
            if segment_dots:
                segment_dots = code == 46
                capture["owner_path_character_checks"] += 1
    if not segment_length or segment_dots and segment_length <= 2:
        _plugin_runtime_file_fail(capture, "candidate_owner_path_unsupported")
        return None
    last_slash = name.rfind("/")
    if last_slash < 0:
        _plugin_runtime_file_fail(capture, "candidate_relative_base_outside_archive")
        return None
    base_end = name.rfind("/", 0, last_slash) + 1
    value_start = capture["inline_table_target_value_span_start"]
    value_end = capture["inline_table_target_value_span_end"]
    if (
        not owner_start
        <= capture["inline_table_span_start"]
        <= value_start
        < value_end
        <= capture["inline_table_span_end"]
        <= owner_end
        <= len(data)
    ):
        _plugin_runtime_file_fail(capture, "candidate_value_bounds")
        return None
    body_length = value_end - value_start - 2
    capture["candidate_value_body_bytes"] = body_length
    if not 1 <= body_length <= limits["value_body_bytes"]:
        capture["candidate_value_valid"] = False
        _plugin_runtime_file_fail(capture, "candidate_value_length")
        return None
    capture["candidate_string_work_upper_bound"] = 8 * (len(name) + body_length + 32)
    capture["candidate_value_validation_performed"] = True
    body = bytearray()
    for offset in range(value_start + 1, value_end - 1):
        code = data[offset]
        capture["candidate_value_source_bytes_loaded"] += 1
        digit_low, digit_high = 48 <= code, code <= 57
        hex_low, hex_high = 97 <= code, code <= 102
        capture["candidate_value_byte_checks"] += 4
        if not ((digit_low and digit_high) or (hex_low and hex_high)):
            capture["candidate_value_valid"] = False
            _plugin_runtime_file_fail(capture, "candidate_value_unsupported")
            return None
        body.append(code)
    capture["candidate_value_valid"] = True
    literal_prefix, target_id, separator, suffix = _PLUGIN_RUNTIME_FILE_PARTS
    path_length = (
        base_end + len(literal_prefix) + len(target_id) + len(separator) + body_length + len(suffix)
    )
    capture["candidate_metadata_prospective_path_codepoints"] = path_length
    if path_length > limits["candidate_path_utf8_bytes"]:
        _plugin_runtime_file_fail(capture, "candidate_path_limit")
        return None
    entry_count = len(entries)
    capture["candidate_metadata_prospective_entry_count"] = entry_count
    if entry_count > limits["packed_js_entry_bound"]:
        _plugin_runtime_file_fail(capture, "candidate_metadata_lookup_incomplete")
        return None
    work = entry_count * (path_length + 2)
    capture.update(
        candidate_metadata_preflight_performed=True,
        candidate_metadata_preflight_count=1,
        candidate_metadata_prospective_work_units=work,
    )
    funded = _plugin_runtime_file_reserve(work, state)
    capture.update(
        candidate_metadata_work_cap_fits=funded,
        candidate_metadata_work_reserved_units=work if funded else 0,
        candidate_metadata_work_remaining_units=_PLUGIN_RUNTIME_FILE_WORK_LIMIT
        - state.get("file_metadata_reserved_units", 0),
    )
    if not funded:
        _plugin_runtime_file_fail(capture, "candidate_metadata_work_limit")
        return None
    candidate_path = (
        name[:base_end] + literal_prefix + target_id + separator + body.decode("ascii") + suffix
    )
    capture.update(
        table_owner_entry=_plugin_runtime_file_identity(owner),
        candidate_path_constructed=True,
        candidate_path_utf8_bytes=len(candidate_path),
        candidate_string_work_upper_bound=8 * (len(name) + path_length + body_length + 32),
        candidate_lookup_performed=True,
    )
    count = 0
    candidate = None
    for entry in entries:
        capture["candidate_index_entries_seen"] += 1
        capture["candidate_path_comparisons"] += 1
        capture["candidate_path_comparison_codepoint_upper_bound"] += path_length
        capture["candidate_metadata_work_actual_counter_upper_bound_units"] += path_length
        if entry[0] == candidate_path:
            count += 1
            candidate = entry if count == 1 else None
    capture.update(
        candidate_lookup_complete=True,
        candidate_path_match_count=count,
        candidate_physical_match_count=0 if not count else 1 if count == 1 else None,
    )
    if count != 1:
        _plugin_runtime_file_fail(
            capture,
            "candidate_path_ambiguous"
            if count
            else "candidate_path_absent_in_validated_packed_js_entries",
        )
        return None
    _, start, end = candidate
    capture["candidate_owner_lookup_performed"] = True
    owners = 0
    for entry in entries:
        capture["candidate_owner_entries_seen"] += 1
        same_start, same_end = entry[1] == start, entry[2] == end
        capture["candidate_range_comparisons"] += 2
        capture["candidate_metadata_work_actual_counter_upper_bound_units"] += 2
        if same_start and same_end:
            owners += 1
    capture.update(candidate_owner_lookup_complete=True, candidate_logical_owner_count=owners)
    if owners != 1:
        _plugin_runtime_file_fail(capture, "candidate_entry_range_ambiguous")
        return None
    fits = 0 <= start <= end <= len(data)
    capture.update(
        candidate_entry=_plugin_runtime_file_identity(candidate), candidate_full_range_mapped=fits
    )
    if start == end:
        _plugin_runtime_file_fail(capture, "candidate_entry_empty")
        return None
    if return_candidate_for_range:
        return candidate
    if not fits:
        _plugin_runtime_file_fail(capture, "candidate_entry_outside_mapped_prefix")
        return None
    capture["candidate_context_truncated"] = end - start > _PLUGIN_RUNTIME_CONTEXT_LIMIT
    return candidate


def _plugin_runtime_file_observation(
    observation: dict, capture: dict, start: int, end: int
) -> dict:
    observation.pop("entry")
    observation.update(
        reference_kind="public_conditional_inline_map_candidate_entry_start",
        context_truncated=capture["candidate_context_truncated"],
        key_span_in_context=start <= capture["key_span_start"] and capture["key_span_end"] <= end,
        target_value_in_context=start <= capture["inline_table_target_value_span_start"]
        and capture["inline_table_target_value_span_end"] <= end,
        getter_candidate_in_context=start <= capture["getter_candidate_span_start"]
        and capture["getter_candidate_span_end"] <= end,
        inline_table_span_in_context=start <= capture["inline_table_span_start"]
        and capture["inline_table_span_end"] <= end,
        js_shape_span_in_context=start <= capture["js_shape_span_start"]
        and capture["js_shape_span_end"] <= end,
    )
    for field in (
        "table_owner_entry",
        "candidate_entry",
        "context_entry_role",
        "provenance_entry_role",
        "candidate_path_basis",
        "candidate_import_prefix",
        "candidate_import_site_reverified",
        "candidate_association_status",
        "getter_candidate_span_start",
        "getter_candidate_span_end",
        "prefix_span_start",
        "prefix_span_end",
        "js_shape_span_start",
        "js_shape_span_end",
        "inline_table_grammar",
        "inline_table_span_start",
        "inline_table_span_end",
        "inline_table_span_bytes",
        "inline_table_target_property_count",
        "inline_table_target_key_span_start",
        "inline_table_target_key_span_end",
        "inline_table_target_value_span_start",
        "inline_table_target_value_span_end",
        "inline_table_target_span_matches_existing",
        "inline_table_local_association_proven",
        "candidate_logical_owner_count",
        "candidate_physical_match_count",
        "candidate_full_range_mapped",
        "candidate_metadata_prospective_entry_count",
        "candidate_metadata_prospective_path_codepoints",
        "candidate_metadata_prospective_work_units",
        "candidate_metadata_work_cap_units",
        "candidate_metadata_work_cap_fits",
        "candidate_metadata_work_reserved_units",
        "candidate_metadata_work_actual_counter_upper_bound_units",
    ):
        observation[field] = capture[field]
    return observation


def _plugin_runtime_file_summary(
    report: dict,
    state: dict,
    capture: dict,
    *,
    capture_key: str = "runtime_symbol_key_getter_file_capture",
    observations_key: str = "runtime_symbol_key_getter_file_observations",
) -> None:
    _plugin_runtime_map_summary(
        report,
        state,
        capture,
        capture_key=capture_key,
        observations_key=observations_key,
    )
    sources = [s[capture_key] for s in report["sources"]]
    remaining = _PLUGIN_RUNTIME_FILE_WORK_LIMIT - state.get("file_metadata_reserved_units", 0)
    capture["candidate_metadata_work_remaining_units"] = remaining
    for source in sources:
        source["candidate_metadata_work_remaining_units"] = remaining
    for field in (
        "candidate_value_source_bytes_loaded",
        "candidate_value_byte_checks",
        "owner_path_codepoints_checked",
        "owner_path_character_checks",
        "candidate_string_work_upper_bound",
        "candidate_index_entries_seen",
        "candidate_path_comparisons",
        "candidate_path_comparison_codepoint_upper_bound",
        "candidate_owner_entries_seen",
        "candidate_range_comparisons",
        "candidate_metadata_preflight_count",
        "candidate_metadata_work_reserved_units",
        "candidate_metadata_work_actual_counter_upper_bound_units",
    ):
        capture[field] = sum(s[field] for s in sources)
    for field in (
        "candidate_value_validation_performed",
        "owner_path_validation_performed",
        "candidate_path_constructed",
        "candidate_lookup_performed",
        "candidate_owner_lookup_performed",
        "candidate_provenance_discarded",
        "candidate_metadata_preflight_performed",
    ):
        capture[field] = any(s[field] for s in sources)
    reached = [
        s
        for s in sources
        if s["owner_path_validation_performed"] or s["candidate_metadata_preflight_performed"]
    ]
    if len(reached) == 1:
        for field in (
            "candidate_value_valid",
            "candidate_value_body_bytes",
            "candidate_path_utf8_bytes",
            "candidate_lookup_complete",
            "candidate_path_match_count",
            "candidate_physical_match_count",
            "candidate_owner_lookup_complete",
            "candidate_logical_owner_count",
            "candidate_failure_kind",
            "candidate_metadata_prospective_entry_count",
            "candidate_metadata_prospective_path_codepoints",
            "candidate_metadata_prospective_work_units",
            "candidate_metadata_work_cap_fits",
        ):
            capture[field] = reached[0][field]
    previous = state["candidate_source"]
    if previous is not None:
        candidate = previous[capture_key]
        for field in (
            "table_owner_entry",
            "candidate_entry",
            "candidate_full_range_mapped",
            "candidate_context_truncated",
            "candidate_failure_kind",
        ):
            capture[field] = candidate[field]


def _plugin_runtime_map_capture() -> dict:
    return {
        "js_shape_query_kind": "exact_existing_OTHER_e_index_plus_doublequoted_dot_js_v1",
        "js_shape_classification_performed": False,
        "js_shape_count": None,
        "js_shape_unclassified_count": None,
        "js_shape_byte_checks": 0,
        "js_shape_inventory_complete": None,
        "js_shape_span_start": None,
        "js_shape_span_end": None,
        "inline_table_grammar": "flat_plain_string_value_table_v1",
        "inline_table_limits": {
            "table_bytes": 262144,
            "numeric_token_bytes": 32,
            "numeric_exponent_digits": 2,
            "numeric_exponent_abs": 32,
            "exact_nonnegative_integer_max": (1 << 53) - 1,
            "quoted_key_body_bytes": 64,
            "plain_value_body_bytes": 128,
            "whitespace_run_bytes": 64,
            "manual_byte_check_factor": 64,
        },
        "inline_table_scan_performed": False,
        "inline_table_span_start": None,
        "inline_table_span_end": None,
        "inline_table_span_bytes": None,
        "inline_table_bytes_loaded": 0,
        "inline_table_byte_checks": 0,
        "inline_table_scan_complete": None,
        "inline_table_lexically_valid": None,
        "inline_table_properties_validated": 0,
        "inline_table_numeric_keys_validated": 0,
        "inline_table_quoted_keys_validated": 0,
        "inline_table_target_property_count": None,
        "inline_table_target_key_span_start": None,
        "inline_table_target_key_span_end": None,
        "inline_table_target_value_span_start": None,
        "inline_table_target_value_span_end": None,
        "inline_table_target_span_matches_existing": None,
        "inline_table_local_association_proven": False,
        "inline_table_failure_offset": None,
        "inline_table_failure_kind": None,
        "runtime_context_read_attempts": 0,
        "runtime_context_read_attempt_limit": 1,
        "combined_records_exported": 0,
        "combined_context_segments_exported": 0,
        "record_budget_policy": "strict_single_context_v1",
        "combined_record_limit_per_source": 16,
        "combined_context_segment_limit_per_source": 16,
    }


class _PluginInlineTableInvalid(Exception):
    pass


class _PluginInlineTableLexer:
    def __init__(self, data: bytes | mmap.mmap, start: int, end: int, capture: dict):
        self.data = data
        self.position = start
        self.end = end
        self.capture = capture
        self.limits = capture["inline_table_limits"]
        self.current = None
        self.targets = 0
        self.unique = None
        self._load()

    def _load(self) -> None:
        self.current = None
        if self.position < self.end:
            self.current = self.data[self.position]
            self.capture["inline_table_bytes_loaded"] += 1

    def advance(self) -> None:
        self.position += 1
        self._load()

    def equals(self, expected: int | None) -> bool:
        self.capture["inline_table_byte_checks"] += 1
        return self.current == expected

    def one_of(self, expected: tuple) -> bool:
        for value in expected:
            if self.equals(value):
                return True
        return False

    def digit(self) -> bool:
        if self.equals(None):
            return False
        self.capture["inline_table_byte_checks"] += 2
        lower = 48 <= self.current
        upper = self.current <= 57
        return lower and upper

    def fail(self, reason: str) -> None:
        self.capture.update(
            inline_table_failure_offset=self.position, inline_table_failure_kind=reason
        )
        raise _PluginInlineTableInvalid(reason)

    def space(self) -> None:
        count = 0
        while self.one_of((32, 9, 10, 13)):
            if count >= self.limits["whitespace_run_bytes"]:
                self.fail("inline_map_whitespace_limit")
            count += 1
            self.advance()

    def expect(self, expected: int) -> None:
        if not self.equals(expected):
            self.fail(
                "inline_map_incomplete" if self.equals(None) else "inline_map_unsupported_syntax"
            )
        self.advance()

    def quoted(self, *, key: bool) -> bool:
        if not self.one_of((34, 39)):
            self.fail("inline_map_unsupported_syntax")
        quote = self.current
        limit = self.limits["quoted_key_body_bytes" if key else "plain_value_body_bytes"]
        size = 0
        target = prototype = key
        self.advance()
        while not self.equals(quote):
            if self.equals(None):
                self.fail("inline_map_incomplete")
            self.capture["inline_table_byte_checks"] += 2
            lower = 32 <= self.current
            upper = self.current <= 126
            if not (lower and upper) or self.equals(92):
                self.fail("inline_map_unsupported_syntax")
            if size >= limit:
                self.fail("inline_map_key_limit" if key else "inline_map_value_limit")
            if target:
                target = size < 6 and self.equals(b"525659"[size])
            if prototype:
                prototype = size < 9 and self.equals(b"__proto__"[size])
            size += 1
            self.advance()
        self.advance()
        if prototype and size == 9:
            self.fail("inline_map_unsupported_syntax")
        return target and size == 6

    def number(self) -> bool:
        start = self.position
        coefficient = fraction = exponent = 0

        def take() -> None:
            if self.position - start >= self.limits["numeric_token_bytes"]:
                self.fail("inline_map_numeric_limit")

        if self.equals(48):
            take()
            self.advance()
            if self.digit():
                self.fail("inline_map_unsupported_numeric")
        else:
            while self.digit():
                take()
                coefficient = 10 * coefficient + self.current - 48
                self.advance()
        if self.equals(46):
            take()
            self.advance()
            if not self.digit():
                self.fail("inline_map_unsupported_numeric")
            while self.digit():
                take()
                coefficient = 10 * coefficient + self.current - 48
                fraction += 1
                self.advance()
        negative = False
        if self.one_of((101, 69)):
            take()
            self.advance()
            if self.one_of((43, 45)):
                negative = self.equals(45)
                take()
                self.advance()
            digits = 0
            if not self.digit():
                self.fail("inline_map_unsupported_numeric")
            while self.digit():
                take()
                if digits >= self.limits["numeric_exponent_digits"]:
                    self.fail("inline_map_numeric_limit")
                digits += 1
                digit = self.current - 48
                if exponent > (self.limits["numeric_exponent_abs"] - digit) // 10:
                    self.fail("inline_map_numeric_limit")
                exponent = 10 * exponent + digit
                self.advance()
        if not self.one_of((58, 32, 9, 10, 13)):
            self.fail("inline_map_unsupported_numeric")
        scale = (-exponent if negative else exponent) - fraction
        if scale < 0:
            divisor = 10 ** (-scale)
            if coefficient % divisor:
                self.fail("inline_map_unsupported_numeric")
            value = coefficient // divisor
        else:
            value = coefficient * 10**scale
        if value > self.limits["exact_nonnegative_integer_max"]:
            self.fail("inline_map_numeric_limit")
        return value == 525659

    def parse(self) -> None:
        self.space()
        if self.equals(None):
            return
        while True:
            key_start = self.position
            quoted = self.one_of((34, 39))
            if quoted:
                target = self.quoted(key=True)
            elif self.digit():
                target = self.number()
            else:
                self.fail("inline_map_unsupported_syntax")
            key_end = self.position
            self.space()
            self.expect(58)
            self.space()
            value_start = self.position
            self.quoted(key=False)
            value_end = self.position
            self.capture["inline_table_properties_validated"] += 1
            self.capture[
                "inline_table_quoted_keys_validated"
                if quoted
                else "inline_table_numeric_keys_validated"
            ] += 1
            if target:
                self.targets += 1
                self.unique = (
                    (key_start, key_end, value_start, value_end) if self.targets == 1 else None
                )
            self.space()
            if self.equals(None):
                return
            self.expect(44)
            self.space()
            if self.equals(None):
                return


def _plugin_runtime_inline_table_probe(data: bytes | mmap.mmap, capture: dict) -> None:
    start, end = capture["prefix_span_end"], capture["js_shape_span_start"]
    capture.update(
        inline_table_span_start=start,
        inline_table_span_end=end,
        inline_table_span_bytes=end - start,
    )
    if not start <= capture["key_span_start"] < capture["key_span_end"] <= end:
        capture["reason"] = "inline_map_key_outside_bounds"
        return
    if end - start > capture["inline_table_limits"]["table_bytes"]:
        capture["reason"] = "inline_map_span_limit"
        return
    capture["inline_table_scan_performed"] = True
    lexer = _PluginInlineTableLexer(data, start, end, capture)
    try:
        lexer.parse()
    except _PluginInlineTableInvalid as error:
        capture.update(
            inline_table_scan_complete=False, inline_table_lexically_valid=False, reason=str(error)
        )
        return
    capture.update(
        inline_table_scan_complete=True,
        inline_table_lexically_valid=True,
        inline_table_target_property_count=lexer.targets,
    )
    if lexer.targets != 1:
        capture["reason"] = (
            "inline_map_target_ambiguous" if lexer.targets else "inline_map_target_absent"
        )
        return
    key_start, key_end, value_start, value_end = lexer.unique
    matches = (key_start, key_end) == (capture["key_span_start"], capture["key_span_end"])
    capture.update(
        inline_table_target_key_span_start=key_start,
        inline_table_target_key_span_end=key_end,
        inline_table_target_value_span_start=value_start,
        inline_table_target_value_span_end=value_end,
        inline_table_target_span_matches_existing=matches,
        inline_table_local_association_proven=matches,
        reason="probe_candidate_unresolved" if matches else "inline_map_target_span_mismatch",
    )


def _plugin_runtime_map_accounting(
    source: dict,
    *,
    capture_key: str = "runtime_symbol_key_getter_map_capture",
    observations_key: str = "runtime_symbol_key_getter_map_observations",
) -> None:
    records = sum(
        len(source[key])
        for key in (
            "references",
            "module_observations",
            "loader_observations",
            "entry_prefix_observations",
            "runtime_symbol_observations",
            "runtime_symbol_member_observations",
            observations_key,
        )
    )
    source[capture_key].update(
        combined_records_exported=records, combined_context_segments_exported=records
    )


def _plugin_runtime_map_summary(
    report: dict,
    state: dict,
    capture: dict,
    *,
    capture_key: str = "runtime_symbol_key_getter_map_capture",
    observations_key: str = "runtime_symbol_key_getter_map_observations",
) -> None:
    sources = report["sources"]
    for source in sources:
        _plugin_runtime_map_accounting(
            source, capture_key=capture_key, observations_key=observations_key
        )
    actual = [source[capture_key] for source in sources]
    for stage in ("js_shape_classification", "inline_table_scan"):
        capture[stage + "_performed"] = any(c[stage + "_performed"] for c in actual)
    for field in (
        "js_shape_byte_checks",
        "inline_table_bytes_loaded",
        "inline_table_byte_checks",
        "inline_table_properties_validated",
        "inline_table_numeric_keys_validated",
        "inline_table_quoted_keys_validated",
        "runtime_context_read_attempts",
        "combined_records_exported",
        "combined_context_segments_exported",
    ):
        capture[field] = sum(c[field] for c in actual)
    js = [c for c in actual if c["js_shape_classification_performed"]]
    if js:
        for field in ("js_shape_count", "js_shape_unclassified_count"):
            capture[field] = sum(c[field] for c in js)
        capture["js_shape_inventory_complete"] = all(c["js_shape_inventory_complete"] for c in js)
    parsed = [c for c in actual if c["inline_table_scan_performed"]]
    if parsed:
        for field in ("inline_table_scan_complete", "inline_table_lexically_valid"):
            capture[field] = all(c[field] for c in parsed)
    previous = state["candidate_source"]
    if previous is not None:
        candidate = previous[capture_key]
        for field in (
            "js_shape_span_start",
            "js_shape_span_end",
            "inline_table_span_start",
            "inline_table_span_end",
            "inline_table_span_bytes",
            "inline_table_target_property_count",
            "inline_table_target_key_span_start",
            "inline_table_target_key_span_end",
            "inline_table_target_value_span_start",
            "inline_table_target_value_span_end",
            "inline_table_target_span_matches_existing",
            "inline_table_local_association_proven",
            "inline_table_failure_offset",
            "inline_table_failure_kind",
        ):
            capture[field] = candidate[field]


def _plugin_runtime_pair_capture() -> dict:
    return {
        "pair_query_kind": "exact_two_wide_other_extrema_segments",
        "pair_segment_limit_bytes": _PLUGIN_RUNTIME_PAIR_SEGMENT_LIMIT,
        "pair_segment_count_limit": 2,
        "pair_read_attempt_limit": 2,
        "pair_record_slot_cost": 1,
        "pair_context_segment_cost": 2,
        "combined_record_limit_per_source": _PLUGIN_REFERENCE_LIMIT,
        "combined_context_segment_limit_per_source": _PLUGIN_REFERENCE_LIMIT + 1,
        "pair_eligible": None,
        "pair_planned_segment_count": None,
        "pair_read_attempts": 0,
        "pair_decoded_segment_count": 0,
        "pair_captured_segment_count": 0,
        "pair_segments": [
            {
                "segment_index": index,
                "token_span_start": None,
                "token_span_end": None,
                "context_start": None,
                "context_end": None,
                "planned_context_bytes": None,
                "context_bytes_read": 0,
                "read_attempted": False,
                "utf8_status": "not_attempted",
            }
            for index in range(2)
        ],
        "combined_records_exported": 0,
        "combined_context_segments_exported": 0,
        "pair_context_gap_bytes": None,
        "record_budget_policy": "pair_entry_group_exception_v1",
    }


def _plugin_runtime_pair_accounting(source: dict) -> None:
    groups = source["runtime_symbol_key_getter_other_pair_observations"]
    prior = sum(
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
    source["runtime_symbol_key_getter_other_pair_capture"].update(
        combined_records_exported=prior + len(groups),
        combined_context_segments_exported=prior + sum(len(g["segments"]) for g in groups),
    )


def _plugin_runtime_pair_observe(
    data: bytes | mmap.mmap, entry: tuple, slots: int, source: dict, state: dict
) -> None:
    capture = source["runtime_symbol_key_getter_other_pair_capture"]
    if capture["lookup_other_count"] != 2:
        capture["reason"] = "pair_requires_exactly_two_other"
        return
    if capture["lookup_other_span_bytes"] <= _PLUGIN_RUNTIME_CONTEXT_LIMIT:
        capture["reason"] = "pair_requires_wide_span"
        return
    if state.get("pair_read_attempts", 0):
        capture["reason"] = "runtime_window_already_read"
        return
    if slots < 1 or _PLUGIN_REFERENCE_LIMIT - slots + 2 > _PLUGIN_REFERENCE_LIMIT + 1:
        capture.update(reason="pair_observation_budget", budget_omitted=True)
        return
    name, entry_start, entry_end = entry
    first, last = capture["lookup_other_span_start"], capture["lookup_other_span_end"]
    tokens = ((first, first + 5), (last - 5, last))
    remaining = _PLUGIN_RUNTIME_PAIR_SEGMENT_LIMIT - 5
    before = min(_PLUGIN_CONTEXT_SIDE, remaining // 2)
    after = min(_PLUGIN_CONTEXT_SIDE, remaining - before)
    plans = tuple(
        (a, z, max(entry_start, a - before), min(entry_end, len(data), z + after))
        for a, z in tokens
    )
    if any(
        not (entry_start <= a < z <= min(entry_end, len(data)) and lo <= a < z <= hi)
        or hi - lo > _PLUGIN_RUNTIME_PAIR_SEGMENT_LIMIT
        for a, z, lo, hi in plans
    ):
        capture["reason"] = "pair_segments_unavailable"
        return
    if plans[0][3] > plans[1][2]:
        capture["reason"] = "pair_segments_not_disjoint"
        return
    capture.update(
        pair_eligible=True,
        pair_planned_segment_count=2,
        pair_context_gap_bytes=plans[1][2] - plans[0][3],
    )
    for row, (a, z, lo, hi) in zip(capture["pair_segments"], plans, strict=True):
        row.update(
            token_span_start=a,
            token_span_end=z,
            context_start=lo,
            context_end=hi,
            planned_context_bytes=hi - lo,
        )
    segments = []
    for index, (row, (a, z, lo, hi)) in enumerate(
        zip(capture["pair_segments"], plans, strict=True)
    ):
        size = hi - lo
        capture["pair_read_attempts"] += 1
        state["pair_read_attempts"] = state.get("pair_read_attempts", 0) + 1
        capture["context_bytes_read"] += size
        capture["total_runtime_context_bytes_read"] += size
        state["context_bytes_read"] += size
        row.update(read_attempted=True, context_bytes_read=size)
        try:
            context = str(memoryview(data)[lo:hi], "utf-8")
        except UnicodeError:
            row["utf8_status"] = "unavailable"
            capture["reason"] = (
                "pair_first_context_utf8_unavailable"
                if index == 0
                else "pair_second_context_utf8_unavailable"
            )
            return
        row["utf8_status"] = "lossless"
        capture["pair_decoded_segment_count"] += 1
        segments.append(
            {
                "segment_index": index,
                "token_span_start": a,
                "token_span_end": z,
                "context_start": lo,
                "context_bytes": size,
                "context_limit_bytes": _PLUGIN_RUNTIME_PAIR_SEGMENT_LIMIT,
                "context": context,
                "context_utf8_lossless": True,
                "context_truncated": lo > entry_start or hi < entry_end,
                "token_in_context": lo <= a and z <= hi,
                "getter_candidate_in_context": lo <= capture["getter_candidate_span_start"]
                and capture["getter_candidate_span_end"] <= hi,
                "key_span_in_context": lo <= capture["key_span_start"]
                and capture["key_span_end"] <= hi,
                "member_span_in_context": lo <= capture["member_span_start"]
                and capture["member_span_end"] <= hi,
            }
        )
    group = {
        "status": "unresolved",
        "reference_kind": "public_p_u_exact_two_other_pair",
        "chunk_id": 525659,
        "entry": {
            "status": "packed_js",
            "relative_path": name,
            "offset": entry_start,
            "size": entry_end - entry_start,
        },
        "all_other_tokens_covered": True,
        "full_other_span_context_covered": False,
        "pair_context_gap_bytes": capture["pair_context_gap_bytes"],
        "record_budget_policy": capture["record_budget_policy"],
        "segments": segments,
        "lexical_context_verified": False,
        "runtime_binding_established": False,
        "mapping_resolved": False,
        "definitions_resolved": False,
    }
    for key in (
        "getter_candidate_span_start",
        "getter_candidate_span_end",
        "prefix_span_start",
        "prefix_span_end",
        "key_occurrence_count",
        "key_span_start",
        "key_span_end",
        "member_occurrence_count",
        "member_span_start",
        "member_span_end",
        "lookup_other_count",
        "lookup_other_span_start",
        "lookup_other_span_end",
        "lookup_other_span_bytes",
        "lookup_other_span_within_limit",
        "lookup_other_span_complete",
        "key_span_before_other_span",
        "lookup_candidate_span_start",
        "lookup_candidate_span_end",
        "key_span_between_opener_and_lookup",
    ):
        group[key] = capture[key]
    source["runtime_symbol_key_getter_other_pair_observations"].append(group)
    capture.update(
        captured_count=1,
        pair_captured_segment_count=2,
        reason="captured_unresolved",
        truncated=True,
    )


def _plugin_runtime_pair_summary(report: dict, state: dict, capture: dict) -> None:
    attempted = None
    for source in report["sources"]:
        _plugin_runtime_pair_accounting(source)
        current = source["runtime_symbol_key_getter_other_pair_capture"]
        for key in (
            "pair_read_attempts",
            "pair_decoded_segment_count",
            "pair_captured_segment_count",
            "combined_records_exported",
            "combined_context_segments_exported",
        ):
            capture[key] += current[key]
        if current["pair_eligible"] is not None:
            capture["pair_eligible"] = bool(capture["pair_eligible"] or current["pair_eligible"])
        if current["pair_planned_segment_count"] is not None:
            capture["pair_planned_segment_count"] = max(
                capture["pair_planned_segment_count"] or 0, current["pair_planned_segment_count"]
            )
        if current["pair_planned_segment_count"] == 2:
            attempted = current
    if attempted is not None:
        capture["pair_segments"] = [dict(row) for row in attempted["pair_segments"]]
    previous = state["candidate_source"]
    if previous is not None:
        current = previous["runtime_symbol_key_getter_other_pair_capture"]
        capture["pair_eligible"] = current["pair_eligible"]
        capture["pair_context_gap_bytes"] = current["pair_context_gap_bytes"]
    elif state["physical_candidate_entries"] > 1 or state["logical_candidate_entries"] > 1:
        capture["pair_eligible"] = False


def _plugin_runtime_key_discard(
    state: dict, reason: str, *, runtime_context_policy: str = "key-v1"
) -> None:
    capture_key, observations_key = _plugin_runtime_context_fields(runtime_context_policy)
    previous = state["candidate_source"]
    if previous is not None:
        previous[observations_key].clear()
        previous[capture_key].update(
            captured_count=0,
            member_occurrence_count=None,
            key_span_start=None,
            key_span_end=None,
            member_span_start=None,
            member_span_end=None,
            ambiguous=True,
            truncated=True,
            reason=reason,
        )
        if runtime_context_policy in (
            "getter-v1",
            "tail-v1",
            "span-v1",
            "pair-v1",
            "map-v1",
            "file-v1",
            "read-v1",
        ):
            previous[capture_key].update(
                getter_candidate_span_start=None, getter_candidate_span_end=None
            )
        if runtime_context_policy in (
            "tail-v1",
            "span-v1",
            "pair-v1",
            "map-v1",
            "file-v1",
            "read-v1",
        ):
            previous[capture_key].update(
                prefix_span_start=None,
                prefix_span_end=None,
                lookup_candidate_span_start=None,
                lookup_candidate_span_end=None,
                key_span_between_opener_and_lookup=None,
            )
        if runtime_context_policy in ("span-v1", "pair-v1", "map-v1", "file-v1", "read-v1"):
            previous[capture_key].update(
                lookup_other_span_start=None,
                lookup_other_span_end=None,
                lookup_other_span_bytes=None,
                lookup_other_span_within_limit=None,
                key_span_before_other_span=None,
            )
        if runtime_context_policy in ("map-v1", "file-v1", "read-v1"):
            previous[capture_key].update(
                inline_table_local_association_proven=False,
                inline_table_target_span_matches_existing=None,
            )
            for field in (
                "js_shape_span_start",
                "js_shape_span_end",
                "inline_table_span_start",
                "inline_table_span_end",
                "inline_table_span_bytes",
                "inline_table_target_key_span_start",
                "inline_table_target_key_span_end",
                "inline_table_target_value_span_start",
                "inline_table_target_value_span_end",
                "inline_table_failure_offset",
            ):
                previous[capture_key][field] = None
        if runtime_context_policy == "file-v1":
            previous[capture_key].update(
                table_owner_entry=None,
                candidate_entry=None,
                candidate_full_range_mapped=None,
                candidate_context_truncated=None,
                candidate_provenance_discarded=True,
            )
        if runtime_context_policy == "pair-v1":
            previous[capture_key].update(
                pair_eligible=False, pair_captured_segment_count=0, pair_context_gap_bytes=None
            )
            for row in previous[capture_key]["pair_segments"]:
                for key in (
                    "token_span_start",
                    "token_span_end",
                    "context_start",
                    "context_end",
                    "planned_context_bytes",
                ):
                    row[key] = None
    if previous is not None and runtime_context_policy == "read-v1":
        _plugin_runtime_read_discard(previous[capture_key])
    state["candidate_source"] = None


def _plugin_runtime_key_observe(
    data: bytes | mmap.mmap,
    index: dict,
    slots: int,
    source: dict,
    broad_state: dict,
    member_state: dict,
    state: dict | None,
    *,
    runtime_context_policy: str = "key-v1",
) -> None:
    capture_key, observations_key = _plugin_runtime_context_fields(runtime_context_policy)
    state = _plugin_runtime_key_state() if state is None else state
    capture = source[capture_key]
    capture["total_runtime_context_bytes_read"] = source["runtime_symbol_member_capture"][
        "shared_runtime_context_bytes_read"
    ]
    if not index.get("scan_performed"):
        capture["reason"] = source["runtime_symbol_member_capture"]["reason"]
        return
    if runtime_context_policy == "pair-v1":
        capture.update(pair_eligible=False, pair_planned_segment_count=0)
    for key in ("key_occurrence_count", "physical_candidate_entries", "logical_candidate_entries"):
        capture[key] = index[key]
        state[key] += index[key]
    capture.update(
        ranges_searched=index["ranges_searched"],
        bytes_searched=index["bytes_searched"],
        scan_performed=True,
        coverage_complete=index["coverage_complete"],
    )
    if state["physical_candidate_entries"] > 1 or state["logical_candidate_entries"] > 1:
        reason = (
            "global_entry_ambiguity"
            if state["physical_candidate_entries"] > 1
            else "ambiguous_entry_range"
        )
        capture.update(ambiguous=True, reason=reason)
        _plugin_runtime_key_discard(state, reason, runtime_context_policy=runtime_context_policy)
        return
    if runtime_context_policy == "read-v1" and state.get("range_attempted"):
        _plugin_runtime_read_fail(capture, "candidate_range_attempt_already_funded")
        return
    candidate = index["candidate"]
    if candidate is None:
        previous = state["candidate_source"]
        if (
            previous is not None
            and previous[capture_key]["reason"] == "old_ambiguities_required"
            and broad_state["candidate_count"] > 1
            and member_state["physical_candidate_entries"] > 1
            and not broad_state["context_bytes_read"]
            and not member_state["context_bytes_read"]
        ):
            previous[capture_key]["reason"] = "candidate_map_unavailable"
        capture.update(
            reason="target_key_absent_in_scanned_member_ranges"
            if index["ranges_searched"]
            else "no_member_candidates_in_scanned_ranges",
            truncated=not index["coverage_complete"],
        )
        return
    state["candidate_source"] = source
    entry, key_start, key_end, member_count, member_start, member_end = candidate
    capture.update(
        key_span_start=key_start,
        key_span_end=key_end,
        member_occurrence_count=member_count,
        member_span_start=member_start,
        member_span_end=member_end,
    )
    span = key_end - key_start
    if span > _PLUGIN_RUNTIME_CONTEXT_LIMIT:
        capture["reason"] = "key_span_limit"
        return
    focus_start, focus_end = key_start, key_end
    if runtime_context_policy in (
        "member-v1",
        "getter-v1",
        "tail-v1",
        "span-v1",
        "pair-v1",
        "map-v1",
        "file-v1",
        "read-v1",
    ):
        focus_start, focus_end = member_start, member_end
        span = focus_end - focus_start
        if span > _PLUGIN_RUNTIME_CONTEXT_LIMIT:
            capture["reason"] = "member_span_limit"
            return
    if (
        broad_state["context_bytes_read"]
        or member_state["context_bytes_read"]
        or state["context_bytes_read"]
    ):
        capture["reason"] = "runtime_window_already_read"
        return
    if broad_state["candidate_count"] <= 1 or member_state["physical_candidate_entries"] <= 1:
        capture["reason"] = "old_ambiguities_required"
        return
    if slots <= 0:
        capture.update(reason="observation_budget", budget_omitted=True)
        return
    name, entry_start, entry_end = entry
    if runtime_context_policy in (
        "getter-v1",
        "tail-v1",
        "span-v1",
        "pair-v1",
        "map-v1",
        "file-v1",
        "read-v1",
    ):
        capture.update(_plugin_runtime_getter_probe(data, entry_start, entry_end))
        if capture["getter_candidate_span_start"] is None:
            return
        focus_start = capture["getter_candidate_span_start"]
        focus_end = capture["getter_candidate_span_end"]
        span = focus_end - focus_start
    if runtime_context_policy == "tail-v1":
        capture.update(_plugin_runtime_tail_probe(data, focus_start, entry_end, key_start, key_end))
        if capture["lookup_candidate_span_start"] is None:
            return
        focus_start = capture["lookup_candidate_span_start"]
        focus_end = capture["lookup_candidate_span_end"]
        span = focus_end - focus_start
    if runtime_context_policy == "span-v1":
        capture.update(
            _plugin_runtime_tail_probe(
                data, focus_start, entry_end, key_start, key_end, collect_other_span=True
            )
        )
        if not capture["lookup_other_span_within_limit"]:
            return
        focus_start = capture["lookup_other_span_start"]
        focus_end = capture["lookup_other_span_end"]
        span = focus_end - focus_start
    if runtime_context_policy == "pair-v1":
        capture.update(
            _plugin_runtime_tail_probe(
                data, focus_start, entry_end, key_start, key_end, collect_other_span=True
            )
        )
        if capture["lookup_other_span_complete"]:
            _plugin_runtime_pair_observe(data, entry, slots, source, state)
        return
    if runtime_context_policy in ("map-v1", "file-v1", "read-v1"):
        capture.update(
            _plugin_runtime_tail_probe(
                data,
                focus_start,
                entry_end,
                key_start,
                key_end,
                collect_other_span=True,
                classify_js_shape=True,
            )
        )
        if not capture["js_shape_inventory_complete"]:
            capture["reason"] = "js_shape_scan_or_classification_incomplete"
            return
        if capture["js_shape_count"] != 1:
            capture["reason"] = (
                "js_shape_ambiguous"
                if capture["js_shape_count"]
                else "js_shape_absent_in_selected_suffix"
            )
            return
        _plugin_runtime_inline_table_probe(data, capture)
        if not capture["inline_table_local_association_proven"]:
            return
        focus_start, focus_end = key_start, key_end
        span = focus_end - focus_start
    if runtime_context_policy == "read-v1":
        _plugin_runtime_read_observe(data, index, entry, source, state)
        return
    if runtime_context_policy == "file-v1":
        file_entry = _plugin_runtime_file_prepare(
            data, index.get("validated_entries"), entry, capture, state
        )
        if file_entry is None:
            return
    remaining = _PLUGIN_RUNTIME_CONTEXT_LIMIT - span
    before = min(_PLUGIN_CONTEXT_SIDE, remaining // 2)
    after = min(_PLUGIN_CONTEXT_SIDE, remaining - before)
    start = max(entry_start, focus_start - before)
    end = min(entry_end, len(data), focus_end + after)
    if runtime_context_policy == "file-v1":
        start = file_entry[1]
        end = min(file_entry[2], start + _PLUGIN_RUNTIME_CONTEXT_LIMIT)
        capture["runtime_context_read_attempts"] += 1
    if runtime_context_policy == "map-v1":
        if (
            not start
            <= capture["inline_table_target_value_span_start"]
            < capture["inline_table_target_value_span_end"]
            <= end
        ):
            capture["reason"] = "inline_map_value_outside_key_context"
            return
        capture["runtime_context_read_attempts"] += 1
    capture["context_bytes_read"] = end - start
    capture["total_runtime_context_bytes_read"] += end - start
    state["context_bytes_read"] += end - start
    try:
        context = str(memoryview(data)[start:end], "utf-8")
    except UnicodeError:
        capture["reason"] = "context_utf8_unavailable"
        return
    observation = {
        "status": "unresolved",
        "reference_kind": "public_p_u_all_other_lookup_span"
        if runtime_context_policy == "span-v1"
        else "public_p_u_lookup_tail_candidate"
        if runtime_context_policy == "tail-v1"
        else "public_p_u_assignment_candidate"
        if runtime_context_policy == "getter-v1"
        else "public_key_selected_member_context"
        if runtime_context_policy == "member-v1"
        else "public_chunk_key_member_cooccurrence",
        "chunk_id": 525659,
        "key_occurrence_count": index["key_occurrence_count"],
        "key_span_start": key_start,
        "key_span_end": key_end,
        "member_occurrence_count": member_count,
        "member_span_start": member_start,
        "member_span_end": member_end,
        "member_span_in_context": start <= member_start and member_end <= end,
        "entry": {
            "status": "packed_js",
            "relative_path": name,
            "offset": entry_start,
            "size": entry_end - entry_start,
        },
        "context_start": start,
        "context_bytes": end - start,
        "context_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
        "context": context,
        "context_truncated": start > entry_start or end < entry_end,
        "context_utf8_lossless": True,
        "lexical_context_verified": False,
        "runtime_binding_established": False,
        "mapping_resolved": False,
        "definitions_resolved": False,
    }
    if runtime_context_policy == "map-v1":
        observation.update(
            reference_kind="public_p_u_inline_table_key_lexical",
            key_span_in_context=start <= key_start and key_end <= end,
            target_value_in_context=start <= capture["inline_table_target_value_span_start"]
            and capture["inline_table_target_value_span_end"] <= end,
        )
        for field in (
            "getter_candidate_span_start",
            "getter_candidate_span_end",
            "prefix_span_start",
            "prefix_span_end",
            "js_shape_span_start",
            "js_shape_span_end",
            "inline_table_grammar",
            "inline_table_span_start",
            "inline_table_span_end",
            "inline_table_span_bytes",
            "inline_table_target_property_count",
            "inline_table_target_key_span_start",
            "inline_table_target_key_span_end",
            "inline_table_target_value_span_start",
            "inline_table_target_value_span_end",
            "inline_table_target_span_matches_existing",
            "inline_table_local_association_proven",
        ):
            observation[field] = capture[field]
    if runtime_context_policy == "member-v1":
        observation["key_span_in_context"] = start <= key_start and key_end <= end
    if runtime_context_policy == "getter-v1":
        observation.update(
            key_span_in_context=start <= key_start and key_end <= end,
            getter_candidate_span_start=focus_start,
            getter_candidate_span_end=focus_end,
            getter_candidate_in_context=start <= focus_start and focus_end <= end,
        )
    if runtime_context_policy == "tail-v1":
        observation.update(
            key_span_in_context=start <= key_start and key_end <= end,
            getter_candidate_span_start=capture["getter_candidate_span_start"],
            getter_candidate_span_end=capture["getter_candidate_span_end"],
            getter_candidate_in_context=start <= capture["getter_candidate_span_start"]
            and capture["getter_candidate_span_end"] <= end,
            prefix_span_start=capture["prefix_span_start"],
            prefix_span_end=capture["prefix_span_end"],
            lookup_candidate_span_start=focus_start,
            lookup_candidate_span_end=focus_end,
            lookup_candidate_in_context=start <= focus_start and focus_end <= end,
        )
    if runtime_context_policy == "span-v1":
        candidate_start = capture["lookup_candidate_span_start"]
        candidate_end = capture["lookup_candidate_span_end"]
        observation.update(
            key_span_in_context=start <= key_start and key_end <= end,
            getter_candidate_span_start=capture["getter_candidate_span_start"],
            getter_candidate_span_end=capture["getter_candidate_span_end"],
            getter_candidate_in_context=start <= capture["getter_candidate_span_start"]
            and capture["getter_candidate_span_end"] <= end,
            prefix_span_start=capture["prefix_span_start"],
            prefix_span_end=capture["prefix_span_end"],
            lookup_candidate_span_start=candidate_start,
            lookup_candidate_span_end=candidate_end,
            lookup_candidate_in_context=None
            if candidate_start is None
            else start <= candidate_start and candidate_end <= end,
            lookup_other_count=capture["lookup_other_count"],
            lookup_other_span_start=focus_start,
            lookup_other_span_end=focus_end,
            lookup_other_span_bytes=span,
            key_span_before_other_span=capture["key_span_before_other_span"],
            lookup_other_span_in_context=start <= focus_start and focus_end <= end,
        )
    if runtime_context_policy == "file-v1":
        observation = _plugin_runtime_file_observation(observation, capture, start, end)
    source[observations_key].append(observation)
    capture.update(
        captured_count=1,
        reason="captured_unresolved",
        truncated=not index["coverage_complete"] or start > entry_start or end < entry_end,
    )


def _plugin_runtime_key_summary(
    report: dict,
    broad_state: dict,
    member_state: dict,
    state: dict,
    *,
    runtime_context_policy: str = "key-v1",
) -> dict:
    capture_key, _ = _plugin_runtime_context_fields(runtime_context_policy)
    capture = _plugin_runtime_context_capture(runtime_context_policy)
    sources = [source[capture_key] for source in report["sources"]]
    scanned = [source for source in sources if source["scan_performed"]]
    for key in ("key_occurrence_count", "physical_candidate_entries", "logical_candidate_entries"):
        capture[key] = state[key] if scanned else None
    for key in ("ranges_searched", "bytes_searched"):
        capture[key] = sum(source[key] for source in scanned)
    previous = state["candidate_source"]
    candidate = previous[capture_key] if previous is not None else None
    if candidate is not None:
        for key in (
            "member_occurrence_count",
            "key_span_start",
            "key_span_end",
            "member_span_start",
            "member_span_end",
        ):
            capture[key] = candidate[key]
    physical, logical = state["physical_candidate_entries"], state["logical_candidate_entries"]
    captured = sum(source["captured_count"] for source in sources)
    capture.update(
        scan_performed=bool(scanned),
        coverage_complete=report["runtime_symbol_member_capture"]["coverage_complete"],
        captured_count=captured,
        context_bytes_read=state["context_bytes_read"],
        total_runtime_context_bytes_read=broad_state["context_bytes_read"]
        + member_state["context_bytes_read"]
        + state["context_bytes_read"],
        ambiguous=physical > 1 or logical > 1,
        budget_omitted=any(source["budget_omitted"] for source in sources),
        truncated=not report["runtime_symbol_member_capture"]["coverage_complete"]
        or any(source["truncated"] for source in scanned),
        reason="global_entry_ambiguity"
        if physical > 1
        else "ambiguous_entry_range"
        if logical > 1
        else "captured_unresolved"
        if captured
        else candidate["reason"]
        if candidate is not None
        else "target_key_absent_in_scanned_member_ranges"
        if capture["ranges_searched"]
        else "no_member_candidates_in_scanned_ranges"
        if scanned
        else "not_scanned",
    )
    if runtime_context_policy in (
        "getter-v1",
        "tail-v1",
        "span-v1",
        "pair-v1",
        "map-v1",
        "file-v1",
        "read-v1",
    ):
        probed = [source for source in sources if source["probe_performed"]]
        capture.update(
            probe_performed=bool(probed),
            probe_scan_complete=bool(probed) and all(s["probe_scan_complete"] for s in probed),
        )
        for key in ("probe_bytes_searched", "classification_byte_checks"):
            capture[key] = sum(source[key] for source in probed)
        for key in (
            "raw_token_match_count",
            "rejected_boundary_count",
            "token_count",
            "simple_assignment_count",
            "invocation_count",
            "other_shape_count",
            "boundary_unclassified_count",
            "spacing_limit_count",
        ):
            capture[key] = sum(source[key] for source in probed) if probed else None
        if candidate is not None:
            for key in ("getter_candidate_span_start", "getter_candidate_span_end"):
                capture[key] = candidate[key]
    if runtime_context_policy in ("tail-v1", "span-v1", "pair-v1", "map-v1", "file-v1", "read-v1"):
        for source in sources:
            if source["prefix_check_performed"]:
                capture["prefix_check_performed"] = True
                capture["prefix_byte_checks"] += source["prefix_byte_checks"]
                capture["prefix_verified"] = (
                    capture["prefix_verified"] is not False and source["prefix_verified"]
                )
            if source["lookup_scan_performed"]:
                capture["lookup_scan_performed"] = True
                for key in ("lookup_bytes_searched", "lookup_classification_byte_checks"):
                    capture[key] += source[key]
                for key in (
                    "lookup_raw_token_match_count",
                    "lookup_known_css_shape_count",
                    "lookup_other_count",
                    "lookup_continuation_unclassified_count",
                ):
                    capture[key] = (capture[key] or 0) + source[key]
                for key in ("lookup_scan_complete", "lookup_classification_complete"):
                    capture[key] = capture[key] is not False and source[key]
        if candidate is not None:
            for key in (
                "prefix_span_start",
                "prefix_span_end",
                "lookup_scan_start",
                "lookup_scan_end",
                "lookup_candidate_span_start",
                "lookup_candidate_span_end",
                "key_span_between_opener_and_lookup",
            ):
                capture[key] = candidate[key]
    if runtime_context_policy in ("span-v1", "pair-v1", "map-v1", "file-v1", "read-v1"):
        for source in sources:
            if source["lookup_other_span_complete"] is not None:
                capture["lookup_other_span_complete"] = (
                    capture["lookup_other_span_complete"] is not False
                    and source["lookup_other_span_complete"]
                )
        if candidate is not None:
            for key in (
                "lookup_other_span_start",
                "lookup_other_span_end",
                "lookup_other_span_bytes",
                "lookup_other_span_within_limit",
                "key_span_before_other_span",
            ):
                capture[key] = candidate[key]
    if runtime_context_policy == "pair-v1":
        _plugin_runtime_pair_summary(report, state, capture)
    if runtime_context_policy == "map-v1":
        _plugin_runtime_map_summary(report, state, capture)
    if runtime_context_policy == "file-v1":
        _plugin_runtime_file_summary(report, state, capture)
    if runtime_context_policy == "read-v1":
        _plugin_runtime_read_summary(report, state, capture)
    return capture


def _plugin_entry_prefix_capture() -> dict:
    return {
        "status": "unresolved",
        "search_scope": "exported_rpc_byte_windows",
        "selector_count": None,
        "selector_offset": None,
        "selector_bytes": None,
        "supporting_reference_indices": [],
        "containing_entry_count": None,
        "support_windows_complete": False,
        "captured_count": 0,
        "prefix_bytes_read": 0,
        "context_limit_bytes": _PLUGIN_ENTRY_PREFIX_LIMIT,
        "ambiguous": False,
        "budget_omitted": False,
        "coverage_complete": False,
        "truncated": True,
        "reason": "not_scanned",
    }


def _plugin_entry_prefix_state() -> dict:
    return {"selector_count": 0, "prefix_bytes_read": 0, "provisional": None, "blocked": None}


def _plugin_entry_prefix_discard(state: dict, reason: str) -> None:
    previous = state["provisional"]
    if previous is not None:
        previous["entry_prefix_observations"].clear()
        previous["entry_prefix_capture"].update(
            captured_count=0, reason=reason, ambiguous=reason == "global_ambiguity"
        )
        state["provisional"] = None


def _plugin_entry_prefix_anchor_relation(
    entries: list, offset: int, references: list, support_indices: list
) -> dict:
    anchor_end = offset + 34
    containers = intersections = 0
    unique_entry = None
    for entry in entries:
        start, end = entry[1], entry[2]
        if start <= offset and anchor_end <= end:
            containers += 1
            unique_entry = entry if containers == 1 else None
        if start < end and start < anchor_end and offset < end:
            intersections += 1
    unique_start = unique_end = rows = None
    if containers == 1:
        unique_start, unique_end = unique_entry[1], unique_entry[2]
        rows = []
        for index in support_indices:
            start = references[index]["context_start"]
            end = start + references[index]["context_bytes"]
            rows.append(
                {
                    "reference_index": index,
                    "context_start": start,
                    "context_end": end,
                    "before_bytes": max(0, unique_start - start),
                    "after_bytes": max(0, end - unique_end),
                }
            )
    return {
        "status": "unresolved",
        "coordinate_system": "archive_bytes_half_open",
        "anchor_start": offset,
        "anchor_end": anchor_end,
        "anchor_containing_js_entries": containers,
        "anchor_intersecting_js_entries": intersections,
        "unique_entry_start": unique_start,
        "unique_entry_end": unique_end,
        "support_relations": rows,
    }


def _plugin_entry_prefix_observe(
    data: bytes | mmap.mmap,
    entries: list | None,
    prior: list,
    slots: int,
    source: dict,
    state: dict | None,
) -> None:
    state = _plugin_entry_prefix_state() if state is None else state
    capture = source["entry_prefix_capture"]
    references = sorted(
        [ref for ref in prior if ref["reference_kind"] == "public_plugin_rpc_literal"],
        key=lambda ref: ref["offset"],
    )
    anchors = {}
    window_limit = 2 * _PLUGIN_CONTEXT_SIDE + max(len(name) + 2 for name in _PLUGIN_RPC_ANCHORS)
    for index, ref in enumerate(references):
        start, length = ref["context_start"], ref["context_bytes"]
        if not 0 <= start <= start + length <= len(data) or not 0 < length <= window_limit:
            state["blocked"] = "support_context_unavailable"
            capture["reason"] = state["blocked"]
            _plugin_entry_prefix_discard(state, state["blocked"])
            return
        for match in _PLUGIN_ENTRY_SELECTOR.finditer(data, start, start + length):
            anchors.setdefault(match.start(), set()).add(index)
    capture.update(selector_count=len(anchors), support_windows_complete=True)
    state["selector_count"] += len(anchors)
    if state["selector_count"] > 1:
        capture.update(reason="global_ambiguity", ambiguous=True)
        _plugin_entry_prefix_discard(state, "global_ambiguity")
        return
    if state["blocked"] is not None:
        capture["reason"] = state["blocked"]
        return
    if not anchors:
        capture.update(containing_entry_count=0, reason="selector_absent_in_captured_contexts")
        return
    offset, supports = next(iter(anchors.items()))
    capture.update(
        selector_offset=offset, selector_bytes=34, supporting_reference_indices=sorted(supports)
    )
    if entries is None:
        capture["reason"] = "unvalidated_index"
        return
    candidates = [
        entry
        for entry in entries
        if any(
            entry[1] <= references[index]["context_start"]
            and references[index]["context_start"] + references[index]["context_bytes"] <= entry[2]
            for index in supports
        )
    ]
    capture["containing_entry_count"] = len(candidates)
    if len(candidates) != 1:
        capture.update(
            reason="ambiguous_containing_entries"
            if candidates
            else "no_containing_validated_js_entry",
            ambiguous=len(candidates) > 1,
        )
        if not candidates:
            source["entry_prefix_anchor_relation"] = _plugin_entry_prefix_anchor_relation(
                entries, offset, references, capture["supporting_reference_indices"]
            )
        return
    if slots <= 0:
        capture.update(reason="observation_budget", budget_omitted=True)
        return
    name, start, entry_end = candidates[0]
    end = min(entry_end, len(data), start + _PLUGIN_ENTRY_PREFIX_LIMIT)
    if end <= start:
        capture["reason"] = "prefix_unavailable_in_mapped_bytes"
        return
    if state["prefix_bytes_read"]:
        capture["reason"] = "prefix_already_read"
        return
    capture["prefix_bytes_read"] = end - start
    state["prefix_bytes_read"] += end - start
    try:
        context = str(memoryview(data)[start:end], "utf-8")
    except UnicodeError:
        state["blocked"] = "prefix_utf8_unavailable"
        capture["reason"] = state["blocked"]
        return
    source["entry_prefix_observations"].append(
        {
            "status": "unresolved",
            "reference_kind": "public_entry_prefix",
            "selector_offset": offset,
            "selector_bytes": 34,
            "supporting_reference_indices": [
                index
                for index in sorted(supports)
                if start <= references[index]["context_start"]
                and references[index]["context_start"] + references[index]["context_bytes"]
                <= entry_end
            ],
            "entry": {
                "status": "packed_js",
                "relative_path": name,
                "offset": start,
                "size": entry_end - start,
            },
            "context_start": start,
            "context_bytes": end - start,
            "context_limit_bytes": _PLUGIN_ENTRY_PREFIX_LIMIT,
            "context": context,
            "context_truncated": end < entry_end,
            "context_utf8_lossless": True,
            "definitions_resolved": False,
            "mapping_resolved": False,
            "lexical_context_verified": False,
            "loader_binding_established": False,
        }
    )
    capture.update(captured_count=1, reason="captured_unresolved")
    state["provisional"] = source


def _plugin_entry_prefix_summary(report: dict, state: dict) -> dict:
    capture = _plugin_entry_prefix_capture()
    sources = [source["entry_prefix_capture"] for source in report["sources"]]
    scanned = [source for source in sources if source["selector_count"] is not None]
    anchored = [source for source in scanned if source["selector_count"]]
    count = state["selector_count"]
    captured = sum(source["captured_count"] for source in sources)
    ambiguous = count > 1 or any(source["ambiguous"] for source in sources)
    capture.update(
        selector_count=count if scanned else None,
        containing_entry_count=sum(source["containing_entry_count"] for source in anchored)
        if scanned and all(source["containing_entry_count"] is not None for source in anchored)
        else None,
        support_windows_complete=bool(sources)
        and all(source["support_windows_complete"] for source in sources),
        captured_count=captured,
        prefix_bytes_read=state["prefix_bytes_read"],
        ambiguous=ambiguous,
        budget_omitted=any(source["budget_omitted"] for source in sources),
        reason="global_ambiguity"
        if count > 1
        else state["blocked"]
        if state["blocked"] is not None
        else "captured_unresolved"
        if captured
        else anchored[0]["reason"]
        if anchored
        else "selector_absent_in_captured_contexts"
        if scanned
        else "not_scanned",
    )
    return capture


class _PluginAsarInvalid(Exception):
    pass


def _plugin_asar_diagnostic_census(header, visit_budget: int) -> dict:
    result = {
        "visit_budget": visit_budget,
        "visits": 0,
        "stop_reason": "visit_limit",
        "complete": False,
        "total_json_nodes": None,
        "max_depth_seen": None,
    }
    frames = []
    value, depth = header, 0
    while result["visits"] < visit_budget:
        result["visits"] += 1
        result["max_depth_seen"] = max(result["max_depth_seen"] or 0, depth)
        if depth > _PLUGIN_ASAR_DEPTH_LIMIT:
            result["stop_reason"] = "depth_limit"
            return result
        children = (
            value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
        )
        if len(children):
            frames.append((iter(children), len(children)))
        while frames and frames[-1][1] == 0:
            frames.pop()
        if not frames:
            result.update(stop_reason="complete", complete=True, total_json_nodes=result["visits"])
            return result
        if result["visits"] == visit_budget:
            return result
        iterator, remaining = frames[-1]
        frames[-1] = (iterator, remaining - 1)
        value, depth = next(iterator), len(frames)
    return result


def _plugin_asar_entries(
    data: bytes | mmap.mmap, size: int, *, census_budget: dict | None = None
) -> tuple[list, dict, dict, dict, dict | None, dict | None]:
    declared = int.from_bytes(data[4:8], "little") if len(data) >= 8 else None
    preflight = {
        "declared_header_bytes": declared,
        "header_limit_bytes": _PLUGIN_ASAR_HEADER_LIMIT,
        "mapped_prefix_bytes": len(data),
        "header_fits_archive": 8 + declared <= size if declared is not None else None,
        "header_fits_mapped_prefix": 8 + declared <= len(data) if declared is not None else None,
        "size_pickle_validated": False,
        "canonical_pickle_validated": False,
        "json_parse_attempted": False,
    }
    metadata = {"status": "unresolved", "reason": "header_incomplete"}
    overlap = None
    validation = {
        "stage": "framing",
        "json_nodes_seen": None,
        "json_frontier_lower_bound": None,
        "max_depth_seen": None,
        "census_complete": False,
        "entries_seen": None,
        "entry_kind": None,
        "schema_check": "minimum_bytes",
        "unexpected_field_count": None,
    }
    try:
        if len(data) < 16:
            raise _PluginAsarInvalid("header_incomplete")
        payload = int.from_bytes(data[:4], "little")
        header_size = int.from_bytes(data[4:8], "little")
        validation["schema_check"] = "size_pickle"
        if payload != 4 or header_size < 8 or header_size % 4:
            raise _PluginAsarInvalid("unsupported_framing")
        preflight["size_pickle_validated"] = True
        validation["schema_check"] = "header_input_limit"
        if header_size > _PLUGIN_ASAR_HEADER_LIMIT:
            raise _PluginAsarInvalid("header_limit")
        body_start = 8 + header_size
        validation["schema_check"] = "header_bounds"
        if body_start > size or body_start > len(data):
            raise _PluginAsarInvalid("header_incomplete")
        string_size = int.from_bytes(data[12:16], "little", signed=True)
        validation["schema_check"] = "header_pickle"
        if (
            int.from_bytes(data[8:12], "little") != header_size - 4
            or string_size < 0
            or header_size != 8 + (string_size + 3) // 4 * 4
            or any(data[16 + string_size : body_start])
        ):
            raise _PluginAsarInvalid("unsupported_framing")
        preflight["canonical_pickle_validated"] = True

        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    validation["schema_check"] = "duplicate_json_key"
                    raise _PluginAsarInvalid("duplicate_json_key")
                result[key] = value
            return result

        def invalid_constant(_value):
            validation["schema_check"] = "json_constant"
            raise _PluginAsarInvalid("header_json")

        try:
            validation.update(stage="utf8", schema_check="utf8_decode")
            text = data[16 : 16 + string_size].decode("utf-8")
            validation.update(stage="json", schema_check="json_parse")
            preflight["json_parse_attempted"] = True
            header = json.loads(
                text,
                object_pairs_hook=unique_object,
                parse_constant=invalid_constant,
            )
            del text
        except (ValueError, UnicodeError, RecursionError):
            raise _PluginAsarInvalid("header_json") from None
        pending = [(header, 0)]
        nodes = 0
        validation.update(stage="tree_budget", json_nodes_seen=0, schema_check="json_depth")
        while pending:
            value, depth = pending.pop()
            nodes += 1
            validation.update(
                json_nodes_seen=nodes,
                json_frontier_lower_bound=None,
                max_depth_seen=max(validation["max_depth_seen"] or 0, depth),
                schema_check="json_depth",
            )
            if depth > _PLUGIN_ASAR_DEPTH_LIMIT:
                raise _PluginAsarInvalid("depth_limit")
            children = (
                value.values()
                if isinstance(value, dict)
                else value
                if isinstance(value, list)
                else ()
            )
            validation.update(
                schema_check="json_nodes",
                json_frontier_lower_bound=nodes + len(pending) + len(children),
            )
            if nodes + len(pending) + len(children) > _PLUGIN_ASAR_NODE_LIMIT:
                raise _PluginAsarInvalid("node_limit")
            pending.extend((child, depth + 1) for child in children)
        validation.update(
            stage="root_schema",
            census_complete=True,
            schema_check="root_fields",
            unexpected_field_count=len(set(header) - {"files"})
            if isinstance(header, dict)
            else None,
        )
        if not isinstance(header, dict) or set(header) != {"files"}:
            raise _PluginAsarInvalid("header_schema")
        pending = [("", header, False)]
        packed = []
        links = unpacked = 0
        validation.update(entries_seen=0)
        while pending:
            path, entry, inherited_unpacked = pending.pop()
            validation.update(
                stage="entry_schema",
                entries_seen=validation["entries_seen"] + 1,
                entry_kind=None,
                schema_check="entry_object",
                unexpected_field_count=None,
            )
            if not isinstance(entry, dict):
                raise _PluginAsarInvalid("entry_schema")
            validation["entry_kind"] = (
                "link"
                if "link" in entry
                else "directory"
                if "files" in entry
                else "unpacked_file"
                if inherited_unpacked or entry.get("unpacked") is True
                else "packed_file"
                if "offset" in entry
                else "unknown"
            )
            if "link" in entry:
                validation.update(
                    schema_check="link_fields", unexpected_field_count=len(set(entry) - {"link"})
                )
                if (
                    set(entry) != {"link"}
                    or not isinstance(entry["link"], str)
                    or not entry["link"]
                ):
                    raise _PluginAsarInvalid("entry_schema")
                links += 1
                continue
            validation["schema_check"] = "entry_flags"
            if "unpacked" in entry and type(entry["unpacked"]) is not bool:
                raise _PluginAsarInvalid("entry_schema")
            excluded = inherited_unpacked or entry.get("unpacked", False)
            if "files" in entry:
                validation.update(
                    schema_check="directory_fields",
                    unexpected_field_count=len(set(entry) - {"files", "unpacked"}),
                )
                if set(entry) - {"files", "unpacked"} or not isinstance(entry["files"], dict):
                    raise _PluginAsarInvalid("entry_schema")
                for name, child in entry["files"].items():
                    relative = f"{path}/{name}" if path else name
                    validation.update(schema_check="member_path", unexpected_field_count=None)
                    if (
                        not name
                        or name in {".", ".."}
                        or any(char in name for char in "/\\:")
                        or any(
                            ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF
                            for char in name
                        )
                    ):
                        raise _PluginAsarInvalid("entry_path")
                    validation["schema_check"] = "path_length"
                    if len(relative.encode("utf-8")) > _PLUGIN_ASAR_PATH_LIMIT:
                        raise _PluginAsarInvalid("path_limit")
                    pending.append((relative, child, excluded))
                continue
            validation.update(
                schema_check="file_fields",
                unexpected_field_count=len(
                    set(entry) - {"offset", "size", "unpacked", "executable", "integrity"}
                ),
            )
            if (
                set(entry) - {"offset", "size", "unpacked", "executable", "integrity"}
                or type(entry.get("size")) is not int
                or not 0 <= entry["size"] <= _PLUGIN_ASAR_SAFE_INTEGER
                or "executable" in entry
                and type(entry["executable"]) is not bool
            ):
                raise _PluginAsarInvalid("entry_schema")
            if "integrity" in entry:
                integrity = entry["integrity"]
                validation.update(
                    schema_check="integrity_fields",
                    unexpected_field_count=len(
                        set(integrity) - {"algorithm", "hash", "blockSize", "blocks"}
                    )
                    if isinstance(integrity, dict)
                    else None,
                )
                if (
                    not isinstance(integrity, dict)
                    or set(integrity) != {"algorithm", "hash", "blockSize", "blocks"}
                    or not isinstance(integrity["algorithm"], str)
                    or not isinstance(integrity["hash"], str)
                    or type(integrity["blockSize"]) is not int
                    or not 0 < integrity["blockSize"] <= _PLUGIN_ASAR_SAFE_INTEGER
                    or not isinstance(integrity["blocks"], list)
                    or any(not isinstance(block, str) for block in integrity["blocks"])
                ):
                    raise _PluginAsarInvalid("entry_schema")
            offset = entry.get("offset")
            validation.update(schema_check="offset_spelling", unexpected_field_count=None)
            if (not excluded or "offset" in entry) and (
                not isinstance(offset, str)
                or re.fullmatch(r"0|[1-9][0-9]{0,15}", offset) is None
                or int(offset) > _PLUGIN_ASAR_SAFE_INTEGER
            ):
                raise _PluginAsarInvalid("entry_offset")
            if excluded:
                unpacked += 1
                continue
            offset = int(offset)
            start = body_start + offset
            end = start + entry["size"]
            validation.update(stage="ranges", schema_check="file_range")
            if offset > _PLUGIN_ASAR_SAFE_INTEGER or not body_start <= start <= end <= size:
                raise _PluginAsarInvalid("entry_range")
            packed.append((path, start, end))
        previous_start = body_start
        previous_end = body_start
        validation.update(
            stage="ranges", entry_kind=None, schema_check="overlap", unexpected_field_count=None
        )
        for _path, start, end in sorted(packed, key=lambda item: (item[1], item[2])):
            if start != end:
                if start == previous_start and end == previous_end:
                    continue
                if start < previous_end:
                    overlap = {
                        "previous_start": previous_start,
                        "previous_end": previous_end,
                        "current_start": start,
                        "current_end": end,
                        "relation": "same_range"
                        if start == previous_start and end == previous_end
                        else "current_contained"
                        if end <= previous_end
                        else "previous_contained"
                        if start == previous_start
                        else "crossing_overlap",
                    }
                    raise _PluginAsarInvalid("entry_overlap")
                previous_end = end
                previous_start = start
        javascript = [item for item in packed if item[0].endswith(".js")]
        metadata.update(
            status="validated",
            reason=None,
            header_bytes=header_size,
            json_nodes=nodes,
            packed_js_entries=len(javascript),
            excluded_links=links,
            excluded_unpacked=unpacked,
            excluded_non_js=len(packed) - len(javascript),
        )
        validation.update(
            stage="complete", entry_kind=None, schema_check=None, unexpected_field_count=None
        )
        return javascript, metadata, preflight, validation, None, overlap
    except _PluginAsarInvalid as error:
        metadata["reason"] = error.args[0]
        census = None
        if error.args[0] == "node_limit":
            budget = (
                {"visit_limit": _PLUGIN_ASAR_DIAGNOSTIC_VISIT_LIMIT, "visits": 0}
                if census_budget is None
                else census_budget
            )
            census = _plugin_asar_diagnostic_census(
                header, min(budget["visit_limit"] - budget["visits"], string_size)
            )
            budget["visits"] += census["visits"]
        return [], metadata, preflight, validation, census, overlap


def _plugin_loader_capture() -> dict:
    return {
        "status": "unresolved",
        "chunk_id": 525659,
        "candidate_count": None,
        "captured_count": 0,
        "duplicate_candidates": False,
        "budget_omitted": False,
        "omitted_candidates": 0,
        "scan_performed": False,
        "coverage_complete": False,
        "absent_in_scanned_ranges": False,
        "lexical_context_verified": False,
        "mapping_resolved": False,
        "reason": "not_scanned",
        "truncated": True,
    }


def _plugin_loader_references(
    data: bytes | mmap.mmap,
    size: int,
    path: Path,
    prior: list,
    slots: int,
    *,
    census_budget: dict | None = None,
    entry_index: dict | None = None,
) -> dict:
    capture = _plugin_loader_capture()
    result = {
        "loader_observations": [],
        "loader_capture": capture,
        "asar_preflight": None,
        "asar_validation": None,
        "asar_diagnostic_census": None,
        "asar_overlap_diagnostic": None,
    }
    if path.suffix == ".asar":
        entries, metadata, preflight, validation, census, overlap = _plugin_asar_entries(
            data, size, census_budget=census_budget
        )
        result["asar_header"] = metadata
        result["asar_preflight"] = preflight
        result["asar_validation"] = validation
        result["asar_diagnostic_census"] = census
        result["asar_overlap_diagnostic"] = overlap
        if entry_index is not None and metadata["status"] == "validated":
            entry_index["entries"] = entries
        if metadata["status"] != "validated":
            capture["reason"] = "asar_header_unresolved"
            return result
    else:
        entries = [(None, 0, size)]
        result["asar_header"] = {"status": "not_applicable"}
    eligible = [
        entry
        for entry in entries
        if any(
            entry[1] <= ref["context_start"]
            and ref["context_start"] + ref["context_bytes"] <= entry[2]
            for ref in prior
        )
    ]
    if not eligible:
        capture["reason"] = "no_prior_public_context"
        return result
    seen_ranges = set()
    for _name, start, end in eligible:
        interval = (start, end)
        if interval in seen_ranges:
            capture["reason"] = "ambiguous_entry_range"
            return result
        seen_ranges.add(interval)
    count = 0
    candidate = None
    for entry in eligible:
        for match in _PLUGIN_CHUNK_KEY.finditer(data, entry[1], min(entry[2], len(data))):
            count += 1
            if count == 1:
                candidate = (entry, match.start("key"), match.end("key"))
    complete = len(data) == size and len(eligible) == len(entries)
    capture.update(
        candidate_count=count,
        duplicate_candidates=count > 1,
        budget_omitted=count == 1 and slots == 0,
        omitted_candidates=count,
        scan_performed=True,
        coverage_complete=complete,
        absent_in_scanned_ranges=count == 0,
        reason="duplicate_candidates"
        if count > 1
        else "observation_budget"
        if count and not slots
        else "absent_in_scanned_ranges"
        if not count
        else "candidate_observed",
    )
    if count == 1 and slots:
        (name, entry_start, entry_end), offset, key_end = candidate
        start = max(entry_start, offset - _PLUGIN_CONTEXT_SIDE)
        end = min(entry_end, len(data), key_end + _PLUGIN_CONTEXT_SIDE)
        raw = data[start:end]
        text = raw.decode("utf-8", errors="replace")
        observation = {
            "reference_kind": "public_chunk_property_candidate",
            "chunk_id": 525659,
            "key_spelling": "single_quoted"
            if data[offset] == 39
            else "double_quoted"
            if data[offset] == 34
            else "decimal",
            "offset": offset,
            "context_start": start,
            "context_bytes": end - start,
            "context": text,
            "context_truncated": start > entry_start or end < entry_end,
            "context_utf8_lossless": text.encode("utf-8") == raw,
            "lexical_context_verified": False,
            "mapping_resolved": False,
            "entry": {
                "status": "packed_js",
                "relative_path": name,
                "offset": entry_start,
                "size": entry_end - entry_start,
            }
            if name is not None
            else {"status": "standalone_js"},
        }
        result["loader_observations"].append(observation)
        capture.update(captured_count=1, omitted_candidates=0)
    capture["truncated"] = (
        not complete
        or capture["omitted_candidates"] > 0
        or any(item["context_truncated"] for item in result["loader_observations"])
    )
    return result


def _plugin_loader_summary(report: dict) -> dict:
    capture = _plugin_loader_capture()
    sources = report["sources"]
    observed = [
        source["loader_capture"] for source in sources if source["loader_capture"]["scan_performed"]
    ]
    count = sum(item["candidate_count"] for item in observed)
    if count > 1:
        for source in sources:
            source["loader_observations"] = []
            local = source["loader_capture"]
            if local["scan_performed"] and local["candidate_count"]:
                local.update(
                    captured_count=0,
                    omitted_candidates=local["candidate_count"],
                    duplicate_candidates=True,
                    reason="duplicate_candidates",
                    truncated=True,
                )
    captured = sum(len(source["loader_observations"]) for source in sources)
    complete = bool(
        report["resource_status"] == "available"
        and not report["source_limit_reached"]
        and not report["discovery_truncated"]
        and not report["linked_entries_skipped"]
        and not report["discovery_errors"]
        and len(observed) == len(sources)
        and all(item["coverage_complete"] for item in observed)
    )
    capture.update(
        candidate_count=count if observed else None,
        captured_count=captured,
        duplicate_candidates=count > 1,
        budget_omitted=any(item["budget_omitted"] for item in observed),
        omitted_candidates=count - captured,
        scan_performed=bool(observed),
        coverage_complete=complete,
        absent_in_scanned_ranges=bool(observed) and count == 0,
        reason="not_scanned"
        if not observed
        else "duplicate_candidates"
        if count > 1
        else "candidate_observed"
        if captured
        else "observation_budget"
        if count
        else "absent_in_scanned_ranges",
        truncated=not complete or any(item["truncated"] for item in observed),
    )
    return capture


def _plugin_module_capture() -> dict:
    return {
        "status": "unresolved",
        "definitions_resolved": False,
        "requested_modules": list(_PLUGIN_MODULES),
        "definition_counts": dict.fromkeys(_PLUGIN_MODULES, 0),
        "captured_modules": [],
        "uncaptured_modules": list(_PLUGIN_MODULES),
        "duplicate_modules": [],
        "budget_omitted_modules": [],
        "omitted_definition_counts": dict.fromkeys(_PLUGIN_MODULES, 0),
        "absent_in_scanned_bytes": [],
        "scan_performed": False,
        "scan_complete": False,
        "truncated": True,
    }


def _plugin_module_references(data: bytes | mmap.mmap, size: int, slots: int) -> tuple[list, dict]:
    capture = _plugin_module_capture()
    counts = capture["definition_counts"]
    first = {}
    for match in _PLUGIN_MODULE_DEFINITION.finditer(data):
        module = match["module"].decode("ascii")
        counts[module] += 1
        if counts[module] == 1:
            first[module] = (match.start("module"), match.end())
    observations = []
    for module in _PLUGIN_MODULES:
        if counts[module] != 1:
            continue
        if len(observations) == slots:
            capture["budget_omitted_modules"].append(module)
            continue
        start, header_end = first[module]
        end = min(len(data), header_end + _PLUGIN_MODULE_CONTEXT_AFTER)
        observations.append(
            {
                "module_id": module,
                "reference_kind": "public_module_observation",
                "offset": start,
                "context_start": start,
                "context_bytes": end - start,
                "context": data[start:end].decode("utf-8", errors="replace"),
                "definition_signature": data[start:header_end].decode("ascii"),
                "context_truncated": end < size,
                "definitions_resolved": False,
            }
        )
    captured = {item["module_id"] for item in observations}
    capture.update(
        captured_modules=sorted(captured),
        uncaptured_modules=sorted(set(_PLUGIN_MODULES) - captured),
        duplicate_modules=[module for module in _PLUGIN_MODULES if counts[module] > 1],
        omitted_definition_counts={
            module: counts[module] - int(module in captured) for module in _PLUGIN_MODULES
        },
        absent_in_scanned_bytes=[module for module in _PLUGIN_MODULES if counts[module] == 0],
        scan_performed=True,
        scan_complete=len(data) == size,
        truncated=bool(
            len(data) < size
            or any(counts[module] > int(module in captured) for module in _PLUGIN_MODULES)
            or any(item["context_truncated"] for item in observations)
        ),
    )
    return observations, capture


def _plugin_linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _plugin_source_paths(resources: Path) -> tuple[list[Path], dict]:
    pending = [resources]
    paths = []
    metadata = {"discovery_truncated": False, "linked_entries_skipped": 0, "discovery_errors": 0}
    entries = 0
    while pending:
        directory = pending.pop()
        try:
            if _plugin_linked(directory):
                metadata["linked_entries_skipped"] += 1
                continue
            with os.scandir(directory) as listing:
                for entry in listing:
                    entries += 1
                    if entries > _PLUGIN_DISCOVERY_LIMIT:
                        metadata["discovery_truncated"] = True
                        return paths, metadata
                    path = Path(entry.path)
                    if entry.is_symlink() or path.is_junction():
                        metadata["linked_entries_skipped"] += 1
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if directory != resources or entry.name == "app":
                            pending.append(path)
                    elif entry.is_file(follow_symlinks=False) and (
                        path.suffix == ".js" or directory == resources and path.suffix == ".asar"
                    ):
                        paths.append(path)
        except OSError:
            metadata["discovery_errors"] += 1
    return paths, metadata


def _plugin_source_references(
    resources: Path,
    path: Path,
    byte_budget: int,
    *,
    census_budget: dict | None = None,
    prefix_state: dict | None = None,
    runtime_state: dict | None = None,
    member_state: dict | None = None,
    key_state: dict | None = None,
    runtime_context_policy: str = "key-v1",
) -> dict:
    capture_key, observations_key = _plugin_runtime_context_fields(runtime_context_policy)
    runtime_state = _plugin_runtime_symbol_state() if runtime_state is None else runtime_state
    member_state = _plugin_runtime_member_state() if member_state is None else member_state
    report = {
        "path": path.relative_to(resources).as_posix(),
        "read_status": "unreadable",
        "bytes_scanned": 0,
        "byte_limit_reached": False,
        "references": [],
        "literal_counts": dict.fromkeys(_PLUGIN_RPC_ANCHORS, 0),
        "references_omitted": False,
        "module_observations": [],
        "module_capture": _plugin_module_capture(),
        "loader_observations": [],
        "loader_capture": _plugin_loader_capture(),
        "asar_header": {"status": "unresolved", "reason": "not_scanned"},
        "asar_preflight": None,
        "asar_validation": None,
        "asar_diagnostic_census": None,
        "asar_overlap_diagnostic": None,
        "entry_prefix_observations": [],
        "entry_prefix_capture": _plugin_entry_prefix_capture(),
        "entry_prefix_anchor_relation": None,
        "runtime_symbol_observations": [],
        "runtime_symbol_capture": _plugin_runtime_symbol_capture(),
        "runtime_symbol_member_capture": _plugin_runtime_member_capture(),
        "runtime_symbol_member_observations": [],
        capture_key: _plugin_runtime_context_capture(runtime_context_policy),
        observations_key: [],
    }
    try:
        current = path
        while current != resources:
            if _plugin_linked(current):
                report["read_status"] = "linked"
                return report
            current = current.parent
        if _plugin_linked(resources) or not path.resolve().is_relative_to(resources.resolve()):
            report["read_status"] = "outside_resources"
            return report
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            report["read_status"] = "not_regular"
            return report
        limit = min(info.st_size, byte_budget)
        report["byte_limit_reached"] = info.st_size > limit
        if info.st_size and not limit:
            report["read_status"] = "byte_budget"
            return report
        references = {name: [] for name in _PLUGIN_RPC_ANCHORS}
        if limit:
            with path.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_dev, opened.st_ino, opened.st_size) != (
                    info.st_dev,
                    info.st_ino,
                    info.st_size,
                ):
                    report["read_status"] = "changed"
                    return report
                with mmap.mmap(stream.fileno(), limit, access=mmap.ACCESS_READ) as data:
                    for match in _PLUGIN_RPC_LITERAL.finditer(data):
                        name = match["method"].decode("ascii")
                        report["literal_counts"][name] += 1
                        if len(references[name]) == _PLUGIN_REFERENCE_LIMIT // len(
                            _PLUGIN_RPC_ANCHORS
                        ):
                            report["references_omitted"] = True
                            continue
                        start = max(0, match.start() - _PLUGIN_CONTEXT_SIDE)
                        end = min(limit, match.end() + _PLUGIN_CONTEXT_SIDE)
                        references[name].append(
                            {
                                "anchor": name,
                                "reference_kind": "public_plugin_rpc_literal",
                                "offset": match.start("method"),
                                "context_start": start,
                                "context_bytes": end - start,
                                "context": data[start:end].decode("utf-8", errors="replace"),
                                "context_truncated": start > 0 or end < info.st_size,
                                "definitions_resolved": False,
                            }
                        )
                    report["module_observations"], report["module_capture"] = (
                        _plugin_module_references(
                            data,
                            info.st_size,
                            _PLUGIN_REFERENCE_LIMIT
                            - sum(len(items) for items in references.values()),
                        )
                    )
                    prior = [item for items in references.values() for item in items] + report[
                        "module_observations"
                    ]
                    entry_index = {}
                    report.update(
                        _plugin_loader_references(
                            data,
                            info.st_size,
                            path,
                            prior,
                            _PLUGIN_REFERENCE_LIMIT - len(prior),
                            census_budget=census_budget,
                            entry_index=entry_index,
                        )
                    )
                    _plugin_entry_prefix_observe(
                        data,
                        entry_index.get("entries"),
                        prior,
                        _PLUGIN_REFERENCE_LIMIT - len(prior) - len(report["loader_observations"]),
                        report,
                        prefix_state,
                    )
                    member_index = {}
                    key_index = {}
                    _plugin_runtime_symbol_observe(
                        data,
                        entry_index.get("entries"),
                        _PLUGIN_REFERENCE_LIMIT
                        - len(prior)
                        - len(report["loader_observations"])
                        - len(report["entry_prefix_observations"]),
                        report,
                        runtime_state,
                        member_index=member_index,
                        key_index=key_index,
                    )
                    _plugin_runtime_member_observe(
                        data,
                        member_index,
                        _PLUGIN_REFERENCE_LIMIT
                        - len(prior)
                        - len(report["loader_observations"])
                        - len(report["entry_prefix_observations"])
                        - len(report["runtime_symbol_observations"]),
                        report,
                        runtime_state,
                        member_state,
                    )
                    if runtime_context_policy in ("file-v1", "read-v1"):
                        key_index["validated_entries"] = entry_index.get("entries")
                    if runtime_context_policy == "read-v1":
                        key_index["range_binding"] = (stream.fileno(), info, opened)
                    _plugin_runtime_key_observe(
                        data,
                        key_index,
                        _PLUGIN_REFERENCE_LIMIT
                        - len(prior)
                        - len(report["loader_observations"])
                        - len(report["entry_prefix_observations"])
                        - len(report["runtime_symbol_observations"])
                        - len(report["runtime_symbol_member_observations"]),
                        report,
                        runtime_state,
                        member_state,
                        key_state,
                        runtime_context_policy=runtime_context_policy,
                    )
        else:
            report["module_observations"], report["module_capture"] = _plugin_module_references(
                b"", info.st_size, _PLUGIN_REFERENCE_LIMIT
            )
        report["references"] = sorted(
            [item for items in references.values() for item in items],
            key=lambda item: item["offset"],
        )
        report.update(read_status="read", bytes_scanned=limit)
    except (OSError, ValueError):
        pass
    if runtime_context_policy == "pair-v1":
        _plugin_runtime_pair_accounting(report)
    if runtime_context_policy == "map-v1":
        _plugin_runtime_map_accounting(report)
    if runtime_context_policy == "file-v1":
        _plugin_runtime_map_accounting(
            report,
            capture_key="runtime_symbol_key_getter_file_capture",
            observations_key="runtime_symbol_key_getter_file_observations",
        )
    if runtime_context_policy == "read-v1":
        _plugin_runtime_map_accounting(
            report,
            capture_key="runtime_symbol_key_getter_read_capture",
            observations_key="runtime_symbol_key_getter_read_observations",
        )
    return report


def bundled_plugin_lifecycle(
    bundle: Path, *, resources: Path | None = None, runtime_context_policy: str = "key-v1"
) -> dict:
    """Observe public RPC literals without resolving bindings, UI state or readiness."""
    if runtime_context_policy not in (
        "key-v1",
        "member-v1",
        "getter-v1",
        "tail-v1",
        "span-v1",
        "pair-v1",
        "map-v1",
        "file-v1",
        "read-v1",
    ):
        raise ValueError("Unsupported runtime context policy")
    capture_key, _ = _plugin_runtime_context_fields(runtime_context_policy)
    prefix_state = _plugin_entry_prefix_state()
    runtime_state = _plugin_runtime_symbol_state()
    member_state = _plugin_runtime_member_state()
    key_state = _plugin_runtime_key_state()
    report = {
        "status": "unresolved",
        "definitions_resolved": False,
        "requested_anchors": list(_PLUGIN_RPC_ANCHORS),
        "captured_anchors": [],
        "uncaptured_anchors": list(_PLUGIN_RPC_ANCHORS),
        "unresolved_anchors": list(_PLUGIN_RPC_ANCHORS),
        "resource_status": "missing",
        "sources": [],
        "source_limit_reached": False,
        "discovery_truncated": False,
        "linked_entries_skipped": 0,
        "discovery_errors": 0,
        "truncated": False,
        "module_capture": _plugin_module_capture(),
        "loader_capture": _plugin_loader_capture(),
        "entry_prefix_capture": _plugin_entry_prefix_capture(),
        "runtime_symbol_capture": _plugin_runtime_symbol_capture(),
        "runtime_symbol_member_capture": _plugin_runtime_member_capture(),
        capture_key: _plugin_runtime_context_capture(runtime_context_policy),
        "asar_diagnostic_census_budget": {
            "visit_limit": _PLUGIN_ASAR_DIAGNOSTIC_VISIT_LIMIT,
            "visits": 0,
        },
    }
    if runtime_context_policy == "member-v1":
        report["runtime_context_selection"] = {
            "policy": "member-v1",
            "key_context": "not_requested",
            "runtime_read_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
        }
    if runtime_context_policy == "getter-v1":
        report["runtime_context_selection"] = {
            "policy": "getter-v1",
            "key_context": "not_requested",
            "member_context": "not_requested",
            "runtime_read_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
        }
    if runtime_context_policy == "tail-v1":
        report["runtime_context_selection"] = {
            "policy": "tail-v1",
            "key_context": "not_requested",
            "member_context": "not_requested",
            "getter_context": "not_requested",
            "runtime_read_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
        }
    if runtime_context_policy == "span-v1":
        report["runtime_context_selection"] = {
            "policy": "span-v1",
            "key_context": "not_requested",
            "member_context": "not_requested",
            "getter_context": "not_requested",
            "tail_context": "not_requested",
            "runtime_read_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
        }
    if runtime_context_policy == "pair-v1":
        report["runtime_context_selection"] = {
            "policy": "pair-v1",
            "key_context": "not_requested",
            "member_context": "not_requested",
            "getter_context": "not_requested",
            "tail_context": "not_requested",
            "span_context": "not_requested",
            "runtime_read_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
            "pair_segment_limit_bytes": _PLUGIN_RUNTIME_PAIR_SEGMENT_LIMIT,
            "pair_segment_count_limit": 2,
            "pair_read_attempt_limit": 2,
            "record_budget_policy": "pair_entry_group_exception_v1",
        }
    if runtime_context_policy == "map-v1":
        report["runtime_context_selection"] = {
            "policy": "map-v1",
            "key_context": "not_requested",
            "member_context": "not_requested",
            "getter_context": "not_requested",
            "tail_context": "not_requested",
            "span_context": "not_requested",
            "pair_context": "not_requested",
            "runtime_read_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
            "runtime_read_attempt_limit": 1,
            "record_budget_policy": "strict_single_context_v1",
            "combined_record_limit_per_source": 16,
            "combined_context_segment_limit_per_source": 16,
        }
    if runtime_context_policy == "file-v1":
        report["runtime_context_selection"] = {
            "policy": "file-v1",
            "key_context": "not_requested",
            "member_context": "not_requested",
            "getter_context": "not_requested",
            "tail_context": "not_requested",
            "span_context": "not_requested",
            "pair_context": "not_requested",
            "map_context": "not_requested",
            "runtime_read_limit_bytes": _PLUGIN_RUNTIME_CONTEXT_LIMIT,
            "runtime_read_attempt_limit": 1,
            "record_budget_policy": "strict_single_context_v1",
            "combined_record_limit_per_source": 16,
            "combined_context_segment_limit_per_source": 16,
            "context_entry_role": "candidate_entry",
            "candidate_association_status": "lexically_conditional_unresolved",
            "candidate_path_basis": "conditional_ASAR_relative_directory_model_plus_accepted_parent_import_and_verified_getter_literals",
            "candidate_metadata_work_cap_units": _PLUGIN_RUNTIME_FILE_WORK_LIMIT,
        }
    if runtime_context_policy == "read-v1":
        report["runtime_context_selection"] = {
            "policy": "read-v1",
            "key_context": "not_requested",
            "member_context": "not_requested",
            "getter_context": "not_requested",
            "tail_context": "not_requested",
            "span_context": "not_requested",
            "pair_context": "not_requested",
            "map_context": "not_requested",
            "runtime_read_limit_bytes": 32768,
            "runtime_read_attempt_limit": 1,
            "record_budget_policy": "strict_single_context_v1",
            "combined_record_limit_per_source": 16,
            "combined_context_segment_limit_per_source": 16,
            "context_entry_role": "candidate_entry",
            "candidate_association_status": "lexically_conditional_unresolved",
            "candidate_path_basis": "conditional_ASAR_relative_directory_model_plus_accepted_parent_import_and_verified_getter_literals",
            "candidate_metadata_work_cap_units": 8388608,
            "file_context": "not_requested",
            "source_io_policy": "same_open_fd_wholly_outside_prefix_v1",
            "additional_source_region_limit_report": 1,
            "additional_source_requested_limit_bytes_report": 32768,
            "additional_source_returned_limit_bytes_report": 32768,
            "additional_source_decode_input_limit_bytes_report": 32768,
            "new_pre_fstat_call_limit_report": 1,
            "new_post_fstat_call_limit_report": 1,
            "new_seek_call_limit_report": 1,
            "new_read_call_limit_report": 1,
            "new_decode_attempt_limit_report": 1,
            "mapped_prefix_scan_budget_unchanged": True,
            "report_record_limit": 256,
            "report_context_segment_limit": 256,
        }
    resources = bundle / "Contents/Resources" if resources is None else resources
    try:
        relative = resources.absolute().relative_to(bundle.absolute())
        if ".." in relative.parts:
            report["resource_status"] = "outside_bundle"
            return report
        current = bundle
        for part in (None, *relative.parts):
            if part is not None:
                current = current / part
            if _plugin_linked(current):
                report["resource_status"] = "linked"
                return report
        if not resources.is_dir():
            report["resource_status"] = "missing" if not resources.exists() else "not_directory"
            return report
        if not resources.resolve().is_relative_to(bundle.resolve()):
            report["resource_status"] = "outside_bundle"
            return report
        paths, metadata = _plugin_source_paths(resources)
        report.update(metadata)
        paths.sort(
            key=lambda path: (
                0
                if path.parent == resources and path.suffix == ".asar"
                else 1
                if path.parent == resources
                else 2,
                path.relative_to(resources).as_posix(),
            )
        )
        report["resource_status"] = "available"
        report["source_limit_reached"] = len(paths) > _PLUGIN_SOURCE_LIMIT
        remaining = _PLUGIN_BYTE_LIMIT
        for path in paths[:_PLUGIN_SOURCE_LIMIT]:
            source = _plugin_source_references(
                resources,
                path,
                remaining,
                census_budget=report["asar_diagnostic_census_budget"],
                prefix_state=prefix_state,
                runtime_state=runtime_state,
                member_state=member_state,
                key_state=key_state,
                runtime_context_policy=runtime_context_policy,
            )
            report["sources"].append(source)
            remaining -= source["bytes_scanned"]
    except ValueError:
        report["resource_status"] = "outside_bundle"
    except OSError:
        report["resource_status"] = "unreadable"
    captured = {ref["anchor"] for source in report["sources"] for ref in source["references"]}
    report["captured_anchors"] = sorted(captured)
    report["uncaptured_anchors"] = sorted(set(_PLUGIN_RPC_ANCHORS) - captured)
    report["truncated"] = bool(
        report["source_limit_reached"]
        or report["discovery_truncated"]
        or report["linked_entries_skipped"]
        or report["discovery_errors"]
        or report["resource_status"] != "available"
        or any(
            source["read_status"] != "read"
            or source["byte_limit_reached"]
            or source["references_omitted"]
            or any(ref["context_truncated"] for ref in source["references"])
            for source in report["sources"]
        )
    )
    capture = report["module_capture"]
    sources = [source["module_capture"] for source in report["sources"]]
    counts = {
        module: sum(source["definition_counts"][module] for source in sources)
        for module in _PLUGIN_MODULES
    }
    captured = {module for source in sources for module in source["captured_modules"]}
    complete = bool(
        report["resource_status"] == "available"
        and not report["source_limit_reached"]
        and not report["discovery_truncated"]
        and not report["linked_entries_skipped"]
        and not report["discovery_errors"]
        and all(source["scan_complete"] for source in sources)
    )
    capture.update(
        definition_counts=counts,
        captured_modules=sorted(captured),
        uncaptured_modules=sorted(set(_PLUGIN_MODULES) - captured),
        duplicate_modules=[module for module in _PLUGIN_MODULES if counts[module] > 1],
        budget_omitted_modules=sorted(
            {module for source in sources for module in source["budget_omitted_modules"]}
        ),
        omitted_definition_counts={
            module: sum(source["omitted_definition_counts"][module] for source in sources)
            for module in _PLUGIN_MODULES
        },
        absent_in_scanned_bytes=[module for module in _PLUGIN_MODULES if counts[module] == 0]
        if any(source["scan_performed"] for source in sources)
        else [],
        scan_performed=any(source["scan_performed"] for source in sources),
        scan_complete=complete,
        truncated=not complete or any(source["truncated"] for source in sources),
    )
    report["loader_capture"] = _plugin_loader_summary(report)
    report["entry_prefix_capture"] = _plugin_entry_prefix_summary(report, prefix_state)
    report["runtime_symbol_capture"] = _plugin_runtime_symbol_summary(report, runtime_state)
    report["runtime_symbol_member_capture"] = _plugin_runtime_member_summary(
        report, runtime_state, member_state
    )
    report[capture_key] = _plugin_runtime_key_summary(
        report,
        runtime_state,
        member_state,
        key_state,
        runtime_context_policy=runtime_context_policy,
    )
    return report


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
