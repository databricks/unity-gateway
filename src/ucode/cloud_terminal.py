"""Shared terminal helpers for the cloud launcher and terminal bookmarks."""

import re
from pathlib import Path

# Keys like `client_secret=…`, `DATABRICKS_TOKEN=…` or `"access_token": "…"`. `\b` never
# matches after an underscore and a JSON key is quoted, so match the whole identifier ending
# in the secret word (with optional quotes) and stop the value at its closing quote.
# Start only at an identifier boundary. Retrying the entire suffix at every character
# makes redacting a long unbroken task answer quadratic.
_SECRET_KEY_VALUE = re.compile(
    r"""(?ix)
    ( ["']? (?<![\w.-]) [\w.-]* (?:token|secret|password|session) ["']? \s* [:=] \s* )
    ( " [^"\r\n]* " | ' [^'\r\n]* ' | \S+ )
    """
)


def _redact_key_value(match: re.Match[str]) -> str:
    key, value = match[1], match[2]
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        return f"{key}{value[0]}<redacted>{value[0]}"
    return f"{key}<redacted>"


def redact(text: str) -> str:
    """Remove credentials from CLI or remote output before it is shown."""
    text = re.sub(r"(?i)(authorization\s*[:=]\s*)[^\r\n]*", r"\1<redacted>", text)
    text = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+", "Bearer <redacted>", text)
    text = re.sub(r"\bdapi[0-9a-f]{20,}\b", "<redacted>", text)
    text = re.sub(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "<redacted>", text)
    return _SECRET_KEY_VALUE.sub(_redact_key_value, text)


def tmux_argv(terminal: str) -> list[str]:
    # One server per launch. Never attach to the user's default server or inherit its config.
    return ["tmux", "-u", "-L", f"ug-cloud-{terminal}", "-f", "/dev/null"]


def agent_title(saved: dict, title: str, *, clip: bool = True) -> str:
    """Sanitize a display title. Never pass it to a shell or use it for selection.

    Search matches the full title; ``clip`` shortens it for display only.
    """
    if not title.isprintable():
        return ""
    directory = Path(saved["directory"]).name
    # Claude Code prefixes a status glyph. Codex appends the working directory.
    title = re.sub(r"^[✳✻✽✶✢·\u2800-\u28ff]\s+", "", title.strip())
    if saved["agent"] == "codex":
        title = title.removesuffix(f" | {directory}").strip()
    if title in {"Claude Code", "Codex", directory}:
        return ""
    title = redact(title)
    return title[:63] + "…" if clip and len(title) > 64 else title
