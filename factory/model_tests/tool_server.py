"""A stdio MCP server whose tools the `tool_call` and `multi_turn` checks have the agent use, and
its registration.

For `tool_call`, its tools have schema shapes that gateways have refused when translating a
request: a tool with no arguments, and an optional argument written as ``anyOf`` string or null.
For `multi_turn`, `next_clue` hands out a chain of clues one call at a time, so the agent has to
make a request per clue, each after the last call's result. The server logs
each call, with whether it fits the schema, so the runner judges the calls themselves and not the
agent's final text.

`serve` uses only the standard library. `register` adds the server to an agent's own MCP config
through ug's writer for that agent, so it needs ucode.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import sys
from pathlib import Path
from typing import cast

NAME = "model_test"
WORD_TOOL = "get_word"
RECORD_TOOL = "record_result"
CLUE_TOOL = "next_clue"
PART_TOOL = "get_part"
PARTS = (1, 2)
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
        "name": PART_TOOL,
        "description": "Return the token for one index, 1 or 2. Takes one integer argument.",
        "inputSchema": {
            "type": "object",
            "properties": {"index": {"type": "integer", "description": "1 or 2."}},
            "required": ["index"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY,
    },
]


def part_token(word: str, index: int) -> str:
    """The token get_part returns for an index: fixed for one served word, different per index."""
    return hashlib.sha256(f"{word}:{index}".encode()).hexdigest()[:10]


def arguments_problem(tool: str, arguments: object) -> str:
    """Why a call's arguments don't fit the tool's schema, or an empty string if they do."""
    # Some agents send no arguments at all for a tool that takes none.
    if tool == WORD_TOOL:
        return "" if arguments in (None, {}) else "get_word takes no arguments."
    if not isinstance(arguments, dict):
        return "The arguments must be an object."
    if tool == PART_TOOL:
        if extra := sorted(set(arguments) - {"index"}):
            return f"Unknown arguments: {', '.join(extra)}."
        index = arguments.get("index")
        # bool is an int in Python, but JSON true is not an index.
        if type(index) is not int or index not in PARTS:
            return "`index` must be the integer 1 or 2."
        return ""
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


def call(params: dict, word: str, log: Path, clues: tuple[str, ...] = ()) -> dict:
    """Answer one tool call and log it. ``clues`` ends with the token the last clue leads to."""
    tool = params.get("name")
    arguments = params.get("arguments")
    if tool not in (WORD_TOOL, RECORD_TOOL, CLUE_TOOL, PART_TOOL):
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
    with log.open("a", encoding="utf-8") as file:
        entry = {"tool": tool, "arguments": arguments, "valid": not problem}
        if tool == PART_TOOL and not problem:
            # The runner reads the tokens back from here, so it needs no copy of the hash.
            entry["result"] = part_token(word, arguments["index"])
        file.write(json.dumps(entry | ({"hop": hop} if tool == CLUE_TOOL else {})) + "\n")
    if problem:
        return {"content": [{"type": "text", "text": problem}], "isError": True}
    if tool == PART_TOOL:
        return {
            "content": [{"type": "text", "text": part_token(word, arguments["index"])}],
            "isError": False,
        }
    if tool == CLUE_TOOL:
        following = clues[cast("int", hop) + 1]
        last = hop == len(clues) - 2
        text = f"The token is {following}." if last else f"The next clue is {following}."
    else:
        text = word if tool == WORD_TOOL else "Recorded."
    return {"content": [{"type": "text", "text": text}], "isError": False}


def reply(message: dict, word: str, log: Path, clues: tuple[str, ...] = ()) -> dict | None:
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
        result = call(params, word, log, clues)
    elif method == "ping":
        result = {}
    else:
        error = {"code": -32601, "message": f"Method not found: {method}"}
        return {"jsonrpc": "2.0", "id": message["id"], "error": error}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def serve(word: str, log: Path, clues: tuple[str, ...] = ()) -> None:
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict) and (response := reply(message, word, log, clues)):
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
    adding = commands.add_parser("register")
    adding.add_argument("harness")
    adding.add_argument("server", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    if options.command == "serve":
        serve(options.word, options.log, tuple(filter(None, options.clues.split(","))))
    else:
        server = options.server[1:] if options.server[:1] == ["--"] else options.server
        register(options.harness, server)


if __name__ == "__main__":
    main()
