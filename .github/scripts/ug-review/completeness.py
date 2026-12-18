#!/usr/bin/env python3
"""Reject incomplete OCR reviews and retain bounded, redacted diagnostics."""

import json
import os
import re
from pathlib import Path

RESULT_PATH = Path("/tmp/ocr-result.json")
STDERR_PATH = Path("/tmp/ocr-stderr.log")


def main() -> None:
    try:
        data = json.loads(RESULT_PATH.read_text())
        if not isinstance(data, dict):
            raise ValueError
    except (OSError, ValueError):
        raise SystemExit(
            "::error::OCR did not produce a valid result; inspect the workflow logs."
        ) from None
    summary = data.get("summary") or {}
    log = STDERR_PATH
    log_text = log.read_text() if log.is_file() else ""
    # Verify the filter output contract before admitting a different CLI.
    filter_contract_supported = os.environ.get("UG_REVIEW_OCR_VERSION") == "1.12.0"
    # Old CLI versions only expose failure markers. Never infer a valid
    # zero-removal decision from one of those failures.
    legacy_failures = len(re.findall(r"\[ocr\] Review filter(?:: failed| failed)", log_text))
    diagnostics = []
    malformed_diagnostic = False
    diagnostic_overflow = False
    diagnostic_count = 0
    failed_diagnostics = 0
    reasons = {
        "valid_filter_result",
        "request_failed",
        "missing_or_ambiguous_choice",
        "nonterminal_stop_reason",
        "ambiguous_filter_tools",
        "invalid_tool_arguments",
        "invalid_comment_ids",
        "unsupported_filter_tool",
        "invalid_filter_json",
        "invalid_comment_id",
        "invalid_response",
    }
    stop_reasons = {
        "stop",
        "end_turn",
        "stop_sequence",
        "tool_calls",
        "tool_use",
        "length",
        "max_tokens",
        "pause_turn",
        "refusal",
        "content_filter",
        "missing",
        "other",
    }
    usage_keys = (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
    )

    def count(value):
        return value if type(value) is int and value >= 0 else None

    def category(value, allowed, fallback):
        return value if isinstance(value, str) and value in allowed else fallback

    for line in log_text.splitlines():
        prefix = "[ocr] Review filter diagnostic: "
        _, marker, payload = line.partition(prefix)
        if not marker:
            continue
        diagnostic_count += 1
        diagnostic_overflow = diagnostic_count > 128
        try:
            item = json.loads(payload)
            if not isinstance(item, dict) or item.get("status") not in ("complete", "failed"):
                raise ValueError
        except (ValueError, TypeError):
            malformed_diagnostic = True
            continue
        failed_diagnostics += (
            item["status"] == "failed" or item.get("reason") != "valid_filter_result"
        )
        # Limit retained metadata, never the responses checked for failure.
        if len(diagnostics) >= 128:
            continue
        usage = item.get("usage")
        tools = item.get("tools")
        # Keep only bounded categories and numeric metadata. Never copy
        # raw output, reasoning, tool arguments, request bodies or errors.
        diagnostics.append(
            {
                "status": item["status"],
                "reason": category(item.get("reason"), reasons, "invalid_response"),
                "stop_reason": category(item.get("stop_reason"), stop_reasons, "other"),
                "usage": {k: count(usage.get(k)) for k in usage_keys}
                if isinstance(usage, dict)
                else None,
                "tools": [
                    t if t in ("approve_all_comments", "report_incorrect_comments") else "other"
                    for t in tools[:64]
                ]
                if isinstance(tools, list)
                else [],
                **{
                    k: count(item.get(k))
                    for k in (
                        "choices",
                        "text_bytes",
                        "thinking_bytes",
                        "candidates",
                        "removed",
                        "max_completion_tokens",
                    )
                },
            }
        )
    filter_failed = legacy_failures > 0 or malformed_diagnostic or failed_diagnostics > 0
    manifest = data.get("manifest")
    inputs = manifest.get("input") if isinstance(manifest, dict) else None
    head = inputs.get("resolved_head") if isinstance(inputs, dict) else None
    head_matches = bool(head and head == os.environ["REVIEW_HEAD"])
    complete = (
        filter_contract_supported
        and not filter_failed
        and (
            data.get("status") == "skipped"
            or (log.is_file() and data.get("status") == "complete" and head_matches)
        )
    )
    diagnostic_report = {
        "complete": complete,
        "head_matches": head_matches,
        "status": data.get("status") if complete else "incomplete",
        "filter_contract_supported": filter_contract_supported,
        "filter_failed": filter_failed,
        "stderr_available": log.is_file(),
        "legacy_failure_markers": legacy_failures,
        "malformed_diagnostic": malformed_diagnostic,
        "diagnostic_overflow": diagnostic_overflow,
        "filter_response_count": diagnostic_count,
        "failed_filter_responses": failed_diagnostics,
        "filter_responses": diagnostics,
        "filter_response_metadata_available": bool(diagnostics),
        "review_usage": {k: count(summary.get(k)) for k in usage_keys},
    }
    safe_json = json.dumps(diagnostic_report, indent=2)
    (Path(os.environ["RUNNER_TEMP"]) / "ug-review-filter-diagnostics.json").write_text(
        safe_json + "\n"
    )
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
        output.write("## Open Code Review\n\n")
        output.write(f"Status: {diagnostic_report['status']}\n\n")
        output.write(
            f"Files reviewed: {count(summary.get('files_reviewed')) or 0:,}; "
            f"findings: {count(summary.get('comments')) or 0:,}; "
            f"tokens: {count(summary.get('total_tokens')) or 0:,}.\n\n"
        )
        elapsed = summary.get("elapsed")
        if (
            isinstance(elapsed, str)
            and len(elapsed) <= 64
            and re.fullmatch(r"(?:\d+(?:\.\d+)?(?:ms|s|m|h)\s*){1,4}", elapsed)
        ):
            output.write(f"Elapsed: {elapsed}.\n\n")
        if filter_failed:
            output.write(
                "**Finding-filter failure:** OCR retained findings without completing "
                "its fact-checking pass. No recommendation is issued.\n"
            )
        output.write(
            "\nRedacted filter diagnostics (missing response metadata is not inferred "
            "from aggregate usage):\n```json\n" + safe_json + "\n```\n"
        )
    if filter_failed:
        raise SystemExit("::error::OCR finding filter failed; the review is incomplete.")
    if not filter_contract_supported:
        raise SystemExit("::error::OCR version has no verified finding-filter output contract.")
    if not log.is_file() and data.get("status") != "skipped":
        raise SystemExit("::error::OCR stderr log is missing; the review is incomplete.")
    if data.get("status") not in ("complete", "skipped"):
        raise SystemExit("::error::OCR review is incomplete; inspect the workflow logs.")
    if data.get("status") == "complete" and not head_matches:
        raise SystemExit("::error::OCR result does not match the requested commit.")


if __name__ == "__main__":
    main()
