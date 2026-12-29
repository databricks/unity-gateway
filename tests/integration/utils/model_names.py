"""Keep models that aren't announced out of evidence anyone can read.

This repository's CI logs and artifacts are public, and a model listing can name a model that isn't.
Any `system.ai` model without a publicly named family is hidden, in every spelling an agent uses.

Run as a script on a folder other programs wrote, before it is uploaded:
    python tests/integration/utils/model_names.py DIRECTORY
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PUBLIC_MODEL_FAMILIES = (
    "amazon-",
    "claude-",
    "deepseek-",
    "gemini-",
    "gemma-",
    "glm-",
    "gpt-",
    "grok-",
    "kimi-",
    "llama-",
    "meta-llama-",
    "qwen",
)
# MCP services share the `system.ai` prefix, and can be one word like a model.
PUBLIC_MCP_SERVICES = frozenset({"atlassian", "dbsql", "github", "gmail", "sandbox", "slack"})
# Tool names such as `system.ai.web_search` have underscores; model names don't.
_MODEL_ID = re.compile(r"system\.ai\.([a-z0-9]+(?:[.-][a-z0-9]+)*)(?![\w-])", re.I)
# Claude Desktop spells an id as the three-digit character codes of each dotted part.
_DESKTOP_PREFIX = r"115121115116101109\.097105\."  # system.ai.
_DESKTOP_ID = re.compile(_DESKTOP_PREFIX + r"((?:\d{3})+(?:\.(?:\d{3})+)*)")
# Claude is offered other families' models under an alias: this prefix, then either spelling.
_ALIAS_PREFIX = r"anthropic-aigw-(?:[0-9a-f]{7,8}-)?"


def _desktop_name(encoded: str) -> str:
    parts = (re.findall(r"\d{3}", part) for part in encoded.split("."))
    return ".".join("".join(chr(int(code)) for code in part) for part in parts)


def unannounced_patterns(text: str) -> frozenset[str]:
    """Regexes for every spelling of the unannounced `system.ai` models that ``text`` names."""
    names = set(_MODEL_ID.findall(text))
    names.update(map(_desktop_name, _DESKTOP_ID.findall(text)))
    patterns = set()
    for name in {name.lower() for name in names}:
        # The added dash lets a family's bare name, such as `system.ai.claude`, count as public.
        if name in PUBLIC_MCP_SERVICES or f"{name}-".startswith(PUBLIC_MODEL_FAMILIES):
            continue
        spelled = r"[-._ ]".join(map(re.escape, re.split(r"[-.]", name)))
        encoded = r"\.".join("".join(f"{ord(c):03d}" for c in part) for part in name.split("."))
        patterns |= {rf"(?:system\.ai\.)?{spelled}", rf"(?:{_DESKTOP_PREFIX})?{encoded}"}
    return frozenset(patterns)


def mask(text: str, patterns: frozenset[str]) -> str:
    for pattern in sorted(patterns, key=len, reverse=True):
        text = re.sub(
            rf"(?<![\w-])({_ALIAS_PREFIX})?{pattern}(?![\w-])", r"\1<model>", text, flags=re.I
        )
    return text


def hide(text: str) -> str:
    """``text`` without the unannounced models it names."""
    return mask(text, unannounced_patterns(text))


def hide_in_report(report) -> None:
    """Hide the names in a pytest report, which feeds both the job log and junit.xml."""
    longrepr = report.longrepr
    text = "" if longrepr is None else str(longrepr)
    # A name spelled out in one part is hidden in all of them, even where only its bare form shows.
    texts = [text, *(content for _, content in report.sections)]
    patterns = frozenset().union(*map(unannounced_patterns, texts))
    if isinstance(longrepr, tuple):  # A skip, which pytest unpacks as (path, line, reason).
        path, line, reason = longrepr
        report.longrepr = (path, line, mask(reason, patterns))
    elif (hidden := mask(text, patterns)) != text:
        report.longrepr = hidden
    report.sections = [(title, mask(content, patterns)) for title, content in report.sections]


def clean(folder: Path) -> tuple[int, int]:
    """Hide the names in ``folder``'s files. If there were any, also remove its images, which can
    show them. Returns how many files were changed and removed."""
    files = [path for path in folder.rglob("*") if path.is_file() and not path.is_symlink()]
    images = [path for path in files if path.suffix.lower() in {".png", ".jpg", ".jpeg"}]
    texts = {
        path: path.read_bytes().decode("utf-8", "surrogateescape")
        for path in files
        if path not in images
    }
    patterns = frozenset().union(*map(unannounced_patterns, texts.values()))
    if not patterns:
        return 0, 0
    changed = 0
    for path, text in texts.items():
        if (hidden := mask(text, patterns)) != text:
            path.write_bytes(hidden.encode("utf-8", "surrogateescape"))
            changed += 1
    for path in images:
        path.unlink()
    return changed, len(images)


if __name__ == "__main__":
    try:
        edited, removed = clean(Path(sys.argv[1]))
    except Exception as error:  # noqa: BLE001 - the message must not name a file or a model
        print(
            "::warning::The evidence isn't uploaded, because checking it for model names failed: "
            f"{type(error).__name__}"
        )
        sys.exit(1)
    print(f"Hid model names in {edited} file(s) and removed {removed} image(s).")
