"""Retain the HTTP boundary reached by Gemini auth-recovery smoke requests."""

import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path


def record(event, started, model, case_id, response=None):
    try:
        if os.environ.get("GITHUB_ACTIONS") != "true" or not os.environ.get("RUNNER_TEMP"):
            return
        fields = {
            "model": (model, r"[A-Za-z0-9._-]{1,150}"),
            "case_id": (case_id, r"[0-9a-f]{24}"),
            "run_id": (os.environ.get("GITHUB_RUN_ID"), r"[0-9]{1,20}"),
            "run_attempt": (os.environ.get("GITHUB_RUN_ATTEMPT"), r"[0-9]{1,10}"),
            "commit": (os.environ.get("GITHUB_SHA"), r"[0-9a-f]{40}"),
        }
        row = {
            name: value if isinstance(value, str) and re.fullmatch(pattern, value) else None
            for name, (value, pattern) in fields.items()
        }
        headers = getattr(response, "headers", {}) or {}
        request_id = headers.get("x-request-id")
        row.update(
            event=event,
            at=datetime.now(UTC).isoformat(),
            elapsed_seconds=round(time.monotonic() - started, 3),
            status=getattr(response, "status", None),
            request_id=request_id
            if isinstance(request_id, str) and re.fullmatch(r"[0-9a-fA-F-]{36}", request_id)
            else None,
        )
        with (Path(os.environ["RUNNER_TEMP"]) / "gemini-smoke-diagnostics.jsonl").open("a") as file:
            file.write(json.dumps(row) + "\n")
    except Exception:
        # Diagnostics must preserve the original HTTP failure or successful response.
        pass
