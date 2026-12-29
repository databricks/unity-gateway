"""Temporary check: which models of each Bedrock provider service the agents are offered.

Prints only model names that providers.json already lists for the service, and a count of
any others, because the job log is public. Makes no inference requests.
"""

import json
import os
import re
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
BEDROCK = {"bedrock_runtime", "bedrock_mantle"}


def status(reason: str | None) -> str:
    if not reason:
        return "ok"
    found = re.search(r"HTTP \d+", reason)
    return found.group(0) if found else "failed"


def show(label: str, models, known: set[str]) -> None:
    models = list(models)
    named = sorted(model for model in models if model in known)
    others = len(models) - len(named)
    print(f"  {label}: {len(models)} models; listed: {', '.join(named) or '-'}; others: {others}")


def main() -> int:
    from ucode import databricks
    from ucode.agents import provider_models

    workspace = os.environ["UCODE_TEST_WORKSPACE"].strip()
    workspace = (workspace if "://" in workspace else f"https://{workspace}").rstrip("/")
    token = os.environ["DATABRICKS_BEARER"].strip()
    provider_models.get_databricks_token = lambda *args, **kwargs: token
    entries = json.loads((HERE / "providers.json").read_text(encoding="utf-8"))
    for entry in entries:
        if entry["provider"] not in BEDROCK:
            continue
        service = entry["service"]
        known = {model for models in entry["models"].values() for model in models}
        print(f"{service} ({entry['provider']}), {len(known)} models in providers.json")
        with open(os.devnull, "w") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
            claude, claude_reason = databricks.list_anthropic_provider_models(
                workspace, token, service
            )
            codex, codex_reason = databricks.list_codex_provider_models(workspace, token, service)
        show(f"Anthropic catalog ({status(claude_reason)})", claude, known)
        show(f"Codex catalog ({status(codex_reason)})", codex, known)
        for tool in ("opencode", "kilo", "pi"):
            try:
                with open(os.devnull, "w") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
                    offered = provider_models.resolve_provider_models_by_api(
                        tool, {"workspace": workspace}, service
                    )
            except Exception as exc:  # noqa: BLE001 - report only the kind of failure
                print(f"  {tool}: {type(exc).__name__}")
                continue
            for api in ("messages", "responses", "chat"):
                show(f"{tool} {api}", getattr(offered, api), known)
    return 0


if __name__ == "__main__":
    sys.exit(main())
