"""A stdio MCP server whose tools the `tool_call`, `multi_turn` and `image_tool_result` checks have
the agent use, and its registration.

For `tool_call`, its tools have schema shapes that gateways have refused when translating a
request: a tool with no arguments, and an optional argument written as ``anyOf`` string or null.
For `multi_turn`, `next_clue` hands out a chain of clues one call at a time, so the agent has to
make a request per clue, each after the last call's result. For `image_tool_result`, `get_image`
returns a PNG of a code, so the agent has to read an image result. The server logs each call, with
whether it fits the schema, so the runner judges the calls themselves and not the agent's final
text.

`serve` uses only the standard library, and so do `image_png` and `mask`, which the runner calls
to draw the picture and store it masked for the server. `register` adds the server to an agent's
own MCP config through ug's writer for that agent, so it needs ucode.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import importlib
import json
import struct
import sys
import zlib
from pathlib import Path
from typing import cast

NAME = "model_test"
WORD_TOOL = "get_word"
RECORD_TOOL = "record_result"
CLUE_TOOL = "next_clue"
IMAGE_TOOL = "get_image"
PROTOCOL_VERSION = "2025-06-18"
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
TOOLS = [
    {
        "name": WORD_TOOL,
        "description": "Return the word to record. Takes no arguments.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": READ_ONLY,
    },
    {
        "name": RECORD_TOOL,
        "description": "Record the word from get_word, with an optional note.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "word": {"type": "string", "description": "The word get_word returned."},
                "note": {
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                    "default": None,
                    "description": "An optional note, or null.",
                },
            },
            "required": ["word"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY,
    },
    {
        "name": CLUE_TOOL,
        "description": "Given a clue, return the next clue, or the token after the last clue.",
        "inputSchema": {
            "type": "object",
            "properties": {"clue": {"type": "string", "description": "The clue you have."}},
            "required": ["clue"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY,
    },
    {
        "name": IMAGE_TOOL,
        "description": "Return an image showing a code. Takes no arguments.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": READ_ONLY,
    },
]
# A 5x7 bitmap font for the digits, drawn large and black on white so a vision model can read it.
FONT = {
    "0": (".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."),
    "1": ("..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."),
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
    "3": ("#####", "...#.", "..#..", "...#.", "....#", "#...#", ".###."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": ("..##.", ".#...", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "...#.", ".##.."),
}
SCALE = 16  # Pixels per font cell.
GAP = 2  # Font cells between two digits.
MARGIN = 64  # White pixels around the digits.


def image_png(code: str) -> bytes:
    """A PNG of the digits in ``code``, drawn from FONT with the standard library."""
    glyph_width, glyph_height = len(FONT["0"][0]), len(FONT["0"])
    width = (len(code) * (glyph_width + GAP) - GAP) * SCALE + 2 * MARGIN
    height = glyph_height * SCALE + 2 * MARGIN
    pixels = bytearray(b"\xff" * (width * height))
    for index, digit in enumerate(code):
        left = MARGIN + index * (glyph_width + GAP) * SCALE
        for row, bits in enumerate(FONT[digit]):
            for column, bit in enumerate(bits):
                if bit != "#":
                    continue
                for y in range(MARGIN + row * SCALE, MARGIN + (row + 1) * SCALE):
                    start = y * width + left + column * SCALE
                    pixels[start : start + SCALE] = bytes(SCALE)
    # Each scanline starts with its filter type, 0 for none.
    scanlines = b"".join(
        b"\x00" + bytes(pixels[y * width : (y + 1) * width]) for y in range(height)
    )
    return _png_file(width, height, scanlines)


def _png_file(width: int, height: int, scanlines: bytes) -> bytes:
    """An 8-bit grayscale PNG file around already filtered scanlines."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(scanlines, 9))
        + chunk(b"IEND", b"")
    )


def arguments_problem(tool: str, arguments: object) -> str:
    """Why a call's arguments don't fit the tool's schema, or an empty string if they do."""
    # Some agents send no arguments at all for a tool that takes none.
    if tool in (WORD_TOOL, IMAGE_TOOL):
        return "" if arguments in (None, {}) else f"{tool} takes no arguments."
    if not isinstance(arguments, dict):
        return "The arguments must be an object."
    if tool == CLUE_TOOL:
        if extra := sorted(set(arguments) - {"clue"}):
            return f"Unknown arguments: {', '.join(extra)}."
        return "" if isinstance(arguments.get("clue"), str) else "`clue` must be a string."
    if extra := sorted(set(arguments) - {"word", "note"}):
        return f"Unknown arguments: {', '.join(extra)}."
    if not isinstance(arguments.get("word"), str):
        return "`word` must be a string."
    if not isinstance(arguments.get("note"), (str, type(None))):
        return "`note` must be a string or null."
    return ""


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


_IMAGES: dict[tuple[Path, str], bytes] = {}


def mask(data: bytes, key: bytes) -> bytes:
    """``data`` XOR'd with a keystream as long as itself, drawn from ``key``. Masking twice with the
    same key gives ``data`` back. A repeated key would give itself away, since a PNG's first bytes
    are always the same."""
    stream = hashlib.shake_256(key).digest(len(data))
    return bytes(byte ^ other for byte, other in zip(data, stream, strict=True))


def served_image(image: Path | None, key: str) -> bytes | None:
    """The PNG get_image returns, or None if there is none. The picture's path is in the agent's
    own config, so the runner stores it masked with ``key``: the file isn't a picture the agent
    could open instead of calling the tool. Each server process reads it as it starts and keeps
    the bytes, since some harnesses start the server twice before any call."""
    if image is None:
        return None
    if (image, key) not in _IMAGES:
        try:
            secret = bytes.fromhex(key)
            png = mask(image.read_bytes(), secret) if secret else b""
        except (OSError, ValueError):
            return None
        if not png.startswith(PNG_SIGNATURE):
            return None
        _IMAGES[image, key] = png
    return _IMAGES[image, key]


def call(
    params: dict,
    word: str,
    log: Path,
    clues: tuple[str, ...] = (),
    image: Path | None = None,
    key: str = "",
) -> dict:
    """Answer one tool call and log it. ``clues`` ends with the token the last clue leads to, and
    ``image`` is the PNG get_image returns, masked with ``key``. The runner draws it, so the code
    never reaches the server's arguments, which sit in the agent's own config."""
    tool = params.get("name")
    arguments = params.get("arguments")
    if tool not in (WORD_TOOL, RECORD_TOOL, CLUE_TOOL, IMAGE_TOOL):
        problem = f"Unknown tool: {tool}."
    else:
        problem = arguments_problem(tool, arguments)
    hop = None
    if tool == CLUE_TOOL and not problem:
        # Any clue in the chain leads on. The order holds because each clue is random, so the agent
        # learns the next one only from the call before.
        clue = cast("dict", arguments)["clue"].strip()
        hop = clues.index(clue) if clue in clues[:-1] else None
        problem = "" if hop is not None else "That isn't a clue this tool handed out."
    png = None
    if tool == IMAGE_TOOL and not problem:
        png = served_image(image, key)
        problem = "" if png else "No image: none was given, or it can't be read with the key."
    with log.open("a", encoding="utf-8") as file:
        entry = {"tool": tool, "arguments": arguments, "valid": not problem}
        file.write(json.dumps(entry | ({"hop": hop} if tool == CLUE_TOOL else {})) + "\n")
    if problem:
        return {"content": [{"type": "text", "text": problem}], "isError": True}
    if tool == IMAGE_TOOL:
        # Once the agent has had the tool result, the file goes, so an agent that got no picture
        # can't decode the file instead. A process that started earlier still holds the bytes.
        with contextlib.suppress(OSError):
            cast("Path", image).unlink(missing_ok=True)
        data = base64.b64encode(cast("bytes", png)).decode("ascii")
        return {
            "content": [{"type": "image", "data": data, "mimeType": "image/png"}],
            "isError": False,
        }
    if tool == CLUE_TOOL:
        following = clues[cast("int", hop) + 1]
        last = hop == len(clues) - 2
        text = f"The token is {following}." if last else f"The next clue is {following}."
    else:
        text = word if tool == WORD_TOOL else "Recorded."
    return {"content": [{"type": "text", "text": text}], "isError": False}


def reply(
    message: dict,
    word: str,
    log: Path,
    clues: tuple[str, ...] = (),
    image: Path | None = None,
    key: str = "",
) -> dict | None:
    """The JSON-RPC response to one message, or None for a notification."""
    if "id" not in message:
        return None
    method, params = message.get("method"), message.get("params") or {}
    if method == "initialize":
        result = {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": NAME, "version": "1"},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        result = call(params, word, log, clues, image, key)
    elif method == "ping":
        result = {}
    else:
        error = {"code": -32601, "message": f"Method not found: {method}"}
        return {"jsonrpc": "2.0", "id": message["id"], "error": error}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def serve(
    word: str, log: Path, clues: tuple[str, ...] = (), image: Path | None = None, key: str = ""
) -> None:
    served_image(image, key)
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict) and (response := reply(message, word, log, clues, image, key)):
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


def register(harness: str, argv: list[str]) -> None:
    """Add the server to the harness's user MCP config, as ug's own MCP setup writes it."""
    if harness == "claude":
        from ucode.agents import claude

        claude.add_claude_mcp_server(NAME, argv)
    elif harness == "codex":
        from ucode.mcp import add_codex_mcp_server

        add_codex_mcp_server(NAME, argv)
    else:
        importlib.import_module(f"ucode.agents.{harness}").write_mcp_server_config(NAME, argv)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    serving = commands.add_parser("serve")
    serving.add_argument("--word", required=True)
    serving.add_argument("--log", type=Path, required=True)
    serving.add_argument("--clues", default="", help="comma-separated; the last is the token")
    serving.add_argument("--image", type=Path, help="the PNG get_image returns, masked")
    serving.add_argument("--image-key", default="", help="the hex key the image is masked with")
    adding = commands.add_parser("register")
    adding.add_argument("harness")
    adding.add_argument("server", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    if options.command == "serve":
        clues = tuple(filter(None, options.clues.split(",")))
        serve(options.word, options.log, clues, options.image, options.image_key)
    else:
        server = options.server[1:] if options.server[:1] == ["--"] else options.server
        register(options.harness, server)


if __name__ == "__main__":
    main()
