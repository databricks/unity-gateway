"""Aggregate network-calls.jsonl logs across CI artifacts to drive incremental whitelisting.

Usage:
    python scripts/mock_llm/summarize_network_calls.py <artifacts_dir>
"""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

from scripts.mock_llm.gateway import normalize_path_for_report


def summarize(root: Path) -> str:
    files = sorted(root.rglob("network-calls.jsonl"))
    if not files:
        return f"No network-calls.jsonl files found under {root}"

    by_endpoint: dict[tuple[str, str, str], dict] = {}
    group_totals: dict[str, Counter[str]] = defaultdict(Counter)

    for path in files:
        job_name = path.relative_to(root).parts[0]
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw_line.strip():
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            group = str(rec.get("endpoint_group") or "unclassified")
            method = str(rec.get("method") or "?")
            norm_path = normalize_path_for_report(str(rec.get("path") or "/"))
            handled = str(rec.get("handled_by") or "unknown")
            status = str(rec.get("status") or "?")
            group_totals[group][handled] += 1

            key = (group, method, norm_path)
            entry = by_endpoint.setdefault(
                key,
                {
                    "mock": 0,
                    "upstream": 0,
                    "statuses": Counter(),
                    "jobs": set(),
                    "resp_keys": set(),
                    "query_keys": set(),
                },
            )
            entry[handled] = entry.get(handled, 0) + 1
            entry["statuses"][status] += 1
            entry["jobs"].add(job_name)
            for rk in rec.get("resp_json_keys") or []:
                entry["resp_keys"].add(str(rk))
            for qk in rec.get("query_keys") or []:
                entry["query_keys"].add(str(qk))

    lines: list[str] = [
        f"# Recorded Network Calls Summary ({len(files)} job log(s))",
        "",
        "## By Endpoint Group (Whitelist Progress)",
        "",
        "| Endpoint Group | Mocked | Upstream (Unmocked) | Total | % Mocked |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    total_mock = total_up = 0
    for group in sorted(group_totals, key=lambda g: -(group_totals[g]["upstream"])):
        m_cnt = group_totals[group]["mock"]
        u_cnt = group_totals[group]["upstream"]
        tot = m_cnt + u_cnt
        total_mock += m_cnt
        total_up += u_cnt
        pct = (100.0 * m_cnt / tot) if tot else 0.0
        lines.append(f"| `{group}` | {m_cnt} | {u_cnt} | {tot} | {pct:.1f}% |")
    grand = total_mock + total_up
    grand_pct = (100.0 * total_mock / grand) if grand else 0.0
    lines.append(
        f"| **TOTAL** | **{total_mock}** | **{total_up}** | **{grand}** | **{grand_pct:.1f}%** |"
    )

    lines.extend(
        [
            "",
            "## Unmocked Upstream Endpoints (Candidates to Whitelist Next)",
            "",
            "| Group | Method | Normalized Path | Upstream Calls | Statuses | Jobs | Observed Response Keys |",
            "| --- | --- | --- | ---: | --- | ---: | --- |",
        ]
    )
    upstream_rows = [(key, data) for key, data in by_endpoint.items() if data["upstream"] > 0]
    upstream_rows.sort(key=lambda item: (-item[1]["upstream"], item[0]))
    for (group, method, norm_path), data in upstream_rows:
        statuses = ", ".join(f"{k}:{v}" for k, v in data["statuses"].most_common(4))
        resp_keys = ", ".join(sorted(data["resp_keys"])[:8])
        lines.append(
            f"| `{group}` | `{method}` | `{norm_path}` | {data['upstream']} | {statuses} | "
            f"{len(data['jobs'])} | `{resp_keys}` |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print("Usage: summarize_network_calls.py <artifacts_dir>", file=sys.stderr)
        return 2
    print(summarize(Path(args[0])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
