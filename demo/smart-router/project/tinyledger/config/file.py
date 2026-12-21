"""Read optional INI configuration without implicit home-directory discovery."""

import configparser
from pathlib import Path
from typing import Any

from .defaults import parse_value


def read_file(path: str | Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    source = Path(path)
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with source.open(encoding="utf-8") as handle:
            parser.read_file(handle)
    except configparser.Error as exc:
        raise ValueError(f"invalid configuration in {source}: {exc}") from exc
    if parser.defaults():
        raise ValueError("INI DEFAULT entries are not supported; use sections")
    result = {}
    for section in parser.sections():
        for name, value in parser.items(section):
            key = f"{section}.{name}"
            result[key] = parse_value(key, value)
    return result


def render_file(values: dict[str, Any]) -> str:
    """Produce a shareable configuration using the same schema as the reader."""
    from io import StringIO

    parser = configparser.ConfigParser(interpolation=None)
    for key, value in sorted(values.items()):
        converted = parse_value(key, value)
        section, name = key.split(".", 1)
        if not parser.has_section(section):
            parser.add_section(section)
        if isinstance(converted, bool):
            text = "true" if converted else "false"
        else:
            text = str(converted)
        parser.set(section, name, text)
    output = StringIO()
    parser.write(output)
    return output.getvalue()
