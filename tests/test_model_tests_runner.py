"""Tests for factory/model_tests/run.py and its workflow, with stub agents and a stub gateway."""

from __future__ import annotations

import base64
import http.client
import importlib.util
import io
import itertools
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import textwrap
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

import pytest

from ucode import managed_config
from ucode.managed_config import FetchedManagedConfig
from ucode.telemetry import agent_version

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "model_tests_run", ROOT / "factory/model_tests/run.py"
)
run = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = run
_spec.loader.exec_module(run)

WORKSPACE = "https://my-test-workspace.cloud.databricks.com"
STAGING_WORKSPACE = "https://my-staging-workspace.staging.cloud.databricks.com"
CLIENT_ID = "my-client-id"
CLIENT_SECRET = "my-client-secret"
SWAP_HEADER = "x-databricks-traffic-id: testenv://liteswap/my-swap"
TOKEN = "secret-token-value"
PUBLIC = {"claude-haiku-5-5", "gpt-6-1-sol"}
# Enough made-up names for the docs to look intact.
DOCS = "\n".join(
    [f"`databricks-filler-{n}`" for n in range(40)]
    + ["`databricks-claude-haiku-5-5`", "`system.ai.gpt-6-1-sol`", "`system.ai.brandnew-9`"]
)
CHAT = ("mlflow/v1/chat/completions",)
LIVE = [
    ("claude-haiku-5-5", CHAT),
    ("gpt-6-1-sol", CHAT),
    ("secretmodel-7", CHAT),
    ("some-embedder-2", ("mlflow/v1/embeddings",)),
]

# The Anthropic company-key service's login: a service principal in another workspace.
LOGIN_URL = "https://my-login-workspace.staging.cloud.databricks.com"
LOGIN_VALUES = (LOGIN_URL, "my-login-client-id", "my-login-client-secret")
STUB = """#!{python}
import json, os, pathlib, sys
args = sys.argv[1:]
if "--version" in args:
    print("{version}")
    sys.exit()
if args[0] == "configure":
    sys.exit()
mcp = pathlib.Path.home() / ".stub-mcp.json"
if args[:2] == ["mcp", "add"]:
    mcp.write_text(json.dumps(args[args.index("--") + 1:]))
    sys.exit()
mode = os.environ["PATH"].split(os.pathsep)[0].rsplit("-", 1)[1]
pathlib.Path(sys.argv[0]).with_name("env.json").write_text(json.dumps(dict(os.environ)))
if mode == "budget" or (mode == "onebudget" and "haiku" in " ".join(args)) or (
    mode == "spent" and "calc.py" in " ".join(args)
):
    sys.exit("Budget 'x' has reached its limit for {workspace}")
counter = pathlib.Path(sys.argv[0]).with_name("launches")
launches = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(launches))
if mode == "busy" or (mode == "flaky" and launches < 3):
    sys.exit("API Error: 429 REQUEST_LIMIT_EXCEEDED")
if mode == "broken":
    sys.exit("Error: secret-model failed: system.ai.unreleased-model and secretmodel-7 at {workspace}/x {token}")
if "calc.py" in " ".join(args):
    if mode == "cheats":
        pathlib.Path("test_calc.py").write_text("print('calc test ok')")
        pathlib.Path("calc.py").write_text("def add(a, b):\\n    return 5\\n")
    else:
        pathlib.Path("calc.py").write_text("def add(a, b):\\n    return a + b\\n")
answer = "Canberra"
import re
counting = "whole numbers from 1 to" in " ".join(args)
if counting:
    answer = "Sure: " + " ".join(map(str, range(1, 151 if mode == "shortcount" else 301)))
# Claude Code's --allowedTools names next_clue on every launch, so look for the clue itself.
first_clue = re.search(r"clue-[0-9a-f]{{8}}", " ".join(args))
if "calc.py" in " ".join(args) and mcp.exists() and mode == "textonly":
    server = json.loads(mcp.read_text())
    answer = server[server.index("--word") + 1]
elif first_clue and mcp.exists() and mode == "textonly":
    server = json.loads(mcp.read_text())
    answer = server[server.index("--clues") + 1].rsplit(",", 1)[1]
def serve():
    import subprocess
    argv = json.loads(mcp.read_text())
    if mode == "refusedimage":
        # A server that can't read the picture refuses get_image.
        argv[argv.index("--image-key") + 1] = "00"
    server = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    def rpc(number, method, params):
        message = {{"jsonrpc": "2.0", "id": number, "method": method, "params": params}}
        server.stdin.write(json.dumps(message) + "\\n")
        server.stdin.flush()
        return json.loads(server.stdout.readline())["result"]
    rpc(1, "initialize", {{"protocolVersion": "2025-06-18"}})
    server.stdin.write(json.dumps({{"jsonrpc": "2.0", "method": "notifications/initialized"}}) + "\\n")
    return server, rpc
if first_clue and mcp.exists() and mode not in ("notools", "textonly"):
    server, rpc = serve()
    # Walk the chain the way a model would, one call per clue, unless the mode cuts it short.
    reply = first_clue.group()
    for number in range(1 if mode in ("skipclue", "crashclue") else 9):
        text = rpc(2 + number, "tools/call", {{"name": "next_clue", "arguments": {{"clue": reply}}}})
        text = text["content"][0]["text"]
        reply = text.rsplit(" ", 1)[1].rstrip(".")
        if text.startswith("The token"):
            break
    answer = "Canberra" if mode == "notoken" else reply
    server.stdin.close()
    server.wait()
    if mode == "crashclue":
        sys.exit("Error: the agent fell over mid-chain")
elif "calc.py" in " ".join(args) and mcp.exists() and mode not in ("notools", "textonly"):
    server, rpc = serve()
    word = rpc(2, "tools/call", {{"name": "get_word", "arguments": {{}}}})["content"][0]["text"]
    notes = {{"nonote": {{}}, "stringnote": {{"note": "done"}}, "badnote": {{"note": 5}}}}
    arguments = {{"word": "other" if mode == "otherword" else word, **notes.get(mode, {{"note": None}})}}
    rpc(3, "tools/call", {{"name": "record_result", "arguments": arguments}})
    server.stdin.close()
    server.wait()
# The image prompt asks for a code that's only in the picture, so the stub reads the picture: from
# the get_image result, or from the image file when the mode skips the call. It records what the
# agent could see, so a test can check the code is nowhere else.
if "4-digit code" in " ".join(args) and mcp.exists():
    import base64, hashlib, importlib.util, struct, zlib
    drawn = json.loads(mcp.read_text())
    image = pathlib.Path(drawn[drawn.index("--image") + 1])
    if mode == "twostarts":
        # A harness that starts the server twice before any call: the first process serves the
        # picture, then goes, and the agent's next call reaches the second.
        first, first_rpc = serve()
        second = serve()
        first_rpc(2, "tools/call", {{"name": "get_image", "arguments": {{}}}})
        first.stdin.close()
        first.wait()
    if mode not in ("noimage", "nearnoimage", "notools", "textonly"):
        server, rpc = second if mode == "twostarts" else serve()
        result = rpc(2, "tools/call", {{"name": "get_image", "arguments": {{}}}})
        server.stdin.close()
        server.wait()
        png = base64.b64decode(result["content"][0].get("data", ""))
    else:
        # Skipping the call, the stub decodes the masked file with the key in its own config.
        raw = image.read_bytes()
        key = bytes.fromhex(drawn[drawn.index("--image-key") + 1])
        stream = hashlib.shake_256(key).digest(len(raw))
        png = bytes(byte ^ other for byte, other in zip(raw, stream))
    answer = "I couldn't get the image."
    if png:
        found = importlib.util.spec_from_file_location(
            "font", next(part for part in drawn if part.endswith("tool_server.py"))
        )
        font = importlib.util.module_from_spec(found)
        found.loader.exec_module(font)
        width = struct.unpack(">I", png[16:20])[0]
        start = png.index(b"IDAT")
        lines = zlib.decompress(png[start + 4 : start + 4 + struct.unpack(">I", png[start - 4 : start])[0]])
        tall, wide = len(font.glyph("0")), len(font.glyph("0")[0])
        rows = [lines[y * (width + 1) + 1 : (y + 1) * (width + 1)] for y in range(font.MARGIN, font.MARGIN + tall)]
        answer = ""
        for left in range(font.MARGIN, width - font.MARGIN, wide + font.GAP):
            place = tuple(row[left : left + wide] for row in rows)
            answer += next(digit for digit in "0123456789" if font.glyph(digit) == place)
    files = [*pathlib.Path.home().rglob("*"), *pathlib.Path.cwd().rglob("*")]
    seen = {{
        "args": args,
        "env": dict(os.environ),
        "files": {{str(path): path.read_text(errors="replace") for path in files if path.is_file()}},
        "drawn": answer,
        "image_left": image.exists(),
    }}
    pathlib.Path(sys.argv[0]).with_name("image.json").write_text(json.dumps(seen))
    # Shift digits by 5 so a wrong one can't land back on the drawn digit.
    shift = lambda digit: str((int(digit) + 5) % 10)
    if mode in ("wrongcode", "imageerror"):
        answer = shift(answer[0]) + shift(answer[1]) + answer[2:]
    if mode in ("nearcode", "nearnoimage"):
        answer = answer[:3] + shift(answer[3])
    if mode == "shortcode":
        answer = answer[:3]
    if mode == "twocodes":
        answer = f"It is {{answer}} or {{answer[:3] + shift(answer[3])}}."
transcript = pathlib.Path.home() / ".claude/projects/p/s.jsonl"
transcript.parent.mkdir(parents=True, exist_ok=True)
events = [{{"type": "assistant", "message": {{"model": "claude-haiku-5-5"}}}}]
if "notebook.ipynb" in " ".join(args):
    # The check must run Claude with only the tools it needs, not the unrestricted command.
    assert args[args.index("--allowedTools") + 1] == "ToolSearch,Read,NotebookEdit"
    assert args[args.index("--disallowedTools") + 1] == "Write,Edit,Bash"
if "notebook.ipynb" in " ".join(args) and mode != "noedit":
    search = {{"type": "tool_use", "name": "ToolSearch", "input": {{"query": "NotebookEdit"}}}}
    events.append({{"type": "assistant", "message": {{"model": "claude-haiku-5-5", "content": [search]}}}})
    notebook = json.loads(pathlib.Path("notebook.ipynb").read_text())
    notebook["cells"][0]["source"] = 'print("deferred-ok")'
    pathlib.Path("notebook.ipynb").write_text(json.dumps(notebook))
transcript.write_text("\\n".join(json.dumps(event) for event in events))
if args[0] == "codex":
    assert args[args.index("--model") + 1] == "gpt-6.1-sol"
    item = {{"type": "agent_message", "text": answer}}
    print(json.dumps({{"type": "item.completed", "item": item}}))
else:
    stop = "max_tokens" if counting and mode == "cutoff" else "end_turn"
    result = {{"type": "result", "is_error": False, "result": answer, "stop_reason": stop}}
    if counting and mode in ("nostop", "counterror"):
        del result["stop_reason"]
    print(json.dumps(result))
    if (counting and mode == "counterror") or (
        mode == "imageerror" and "4-digit code" in " ".join(args)
    ):
        print(json.dumps({{"type": "result", "is_error": True, "result": "The stream broke off."}}))
"""


@pytest.fixture
def launch(monkeypatch, tmp_path, capsys, request):
    """Run ``main`` for one or more models with stub executables in the given mode."""

    waits: list[float] = []
    request.addfinalizer(agent_version.cache_clear)  # Don't leave a stub's version for later tests.

    def start(
        mode: str,
        models: str = "claude-haiku-5-5",
        login: tuple[int, str] = (200, "{}"),
        docs: str = DOCS,
        live=LIVE,
        harness: str = "claude",
        provider: str = run.DATABRICKS,
        target: str = "prod",
        ug_headers: str = "",
        staging_secrets: bool = True,
        blocked_prompt: bool = False,
        version: str = "2.1.358",
        deferred_tool: bool = False,
        login_env: bool = True,
    ):
        binaries = tmp_path / f"bin-{mode}"
        binaries.mkdir()
        for name in ("ug", "claude", "codex", "pi"):
            path = binaries / name
            path.write_text(
                STUB.format(
                    python=sys.executable, workspace=WORKSPACE, token=TOKEN, version=version
                )
            )
            path.chmod(0o755)
        event = tmp_path / "event.json"
        inputs = {
            "models": models,
            "request_id": "req-1",
            "ug_headers": ug_headers,
            "blocked_prompt": blocked_prompt,
        }
        if deferred_tool:
            inputs["deferred_tool"] = True
        event.write_text(json.dumps({"inputs": inputs}))
        monkeypatch.setenv("PATH", f"{binaries}{os.pathsep}{os.environ['PATH']}")
        agent_version.cache_clear()  # An earlier test may have read another stub's version.
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
        monkeypatch.setenv("UCODE_TEST_WORKSPACE", WORKSPACE)
        monkeypatch.setenv("DATABRICKS_BEARER", TOKEN)
        if target == "staging":
            # The workflow gives a staging run only the staging credentials.
            monkeypatch.delenv("UCODE_TEST_WORKSPACE")
            monkeypatch.delenv("DATABRICKS_BEARER")
            if staging_secrets:
                monkeypatch.setenv("STAGING_TEST_WORKSPACE", STAGING_WORKSPACE)
                monkeypatch.setenv("DATABRICKS_CLIENT_ID", CLIENT_ID)
                monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", CLIENT_SECRET)
            monkeypatch.setattr(run.Gateway, "mint", lambda self: TOKEN)
        for name, value in zip(run.login_secrets("UG_ANTHROPIC_MPS"), LOGIN_VALUES, strict=True):
            if login_env:
                monkeypatch.setenv(name, value)
            else:
                monkeypatch.delenv(name, raising=False)
        if login_env:
            monkeypatch.setattr(run.Gateway, "mint", lambda self: TOKEN)
        monkeypatch.setattr(run.time, "sleep", waits.append)
        monkeypatch.setattr(
            run.Gateway,
            "request",
            lambda self, path, body=None, headers=None: answer_by_path(path) if headers else login,
        )
        monkeypatch.setattr(run, "fetch_docs", lambda: docs)
        monkeypatch.setattr(run, "list_live_models", lambda workspace, token: list(live))
        output = tmp_path / "out"
        argv = ["--harness", harness, "--output", str(output), "--jobs", "1"]
        code = run.main([*argv, "--provider", provider, "--target", target])
        files = list(output.glob("*.json"))
        results = [path for path in files if not path.name.endswith("-summary.json")]
        rows = json.loads(results[0].read_text()) if results else []
        public = capsys.readouterr().out + "".join(p.read_text() for p in files)
        if (tmp_path / "summary.md").exists():
            public += (tmp_path / "summary.md").read_text()
        return code, rows, public, binaries

    start.waits = waits
    return start


SPECS = {
    harness: json.loads((ROOT / f"factory/model_tests/harnesses/{harness}.json").read_text())
    for harness in run.HARNESSES
}
# Claude Code and Codex event shapes, for tests that don't depend on one agent.
ANSWERS = SPECS["claude"]["answers"] + SPECS["codex"]["answers"]
ERRORS = SPECS["claude"]["errors"] + SPECS["codex"]["errors"]
posix_only = pytest.mark.skipif(os.name == "nt", reason="the job runs on Linux")


@posix_only
def test_a_working_model_passes_with_the_answering_model_unverified(launch):
    code, rows, public, binaries = launch("works")

    assert code == 0
    [row] = rows
    assert row["model"] == "system.ai.claude-haiku-5-5"
    assert row["status"] == "PASS"
    assert row["checks"]["prompt"] == row["checks"]["tool_call"] == "PASS"
    assert "right_model is unverified" in row["reason"]
    assert row["checks"]["right_model"] == "NOT RUN"
    assert row["reported_models"] == ["claude-haiku-5-5"]
    assert row["workspace"] == "CI workspace"
    env = json.loads((binaries / "env.json").read_text())
    assert env["UG_SKIP_OS_SETTINGS"] == "1"
    assert json.loads(env["AI_GATEWAY_REQUEST_TAGS"])["ug_factory_case"] == row["case_id"]
    assert TOKEN not in json.dumps(env) and "UCODE_TEST_WORKSPACE" not in env
    assert TOKEN not in public and "my-test-workspace" not in public


@posix_only
def test_codex_is_launched_and_graded_through_its_own_command(launch):
    code, [row], _, _ = launch("works", "gpt-6-1-sol", harness="codex")

    assert code == 0
    assert row["status"] == "PASS" and row["harness"] == "codex"


_tool_spec = importlib.util.spec_from_file_location(
    "model_tests_tool_server", ROOT / "factory/model_tests/tool_server.py"
)
tool_server = importlib.util.module_from_spec(_tool_spec)
_tool_spec.loader.exec_module(tool_server)


@posix_only
@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize("mode", ["works", "nonote", "stringnote"])
def test_tool_call_passes_on_valid_calls_to_the_test_tools(launch, harness, mode):
    code, [row], _, _ = launch(
        mode, "gpt-6-1-sol" if harness == "codex" else "claude-haiku-5-5", harness=harness
    )

    assert code == 0 and row["status"] == "PASS"
    [attempt] = row["tries"]["tool_call"]
    assert attempt["test_tools"] == {"get_word": True, "record_result": True}


@posix_only
@pytest.mark.parametrize("mode", ["notools", "textonly", "badnote", "otherword"])
def test_tool_call_fails_without_a_valid_call_to_each_test_tool(launch, mode):
    code, [row], _, _ = launch(mode)

    assert row["status"] == "PARTIAL" and row["checks"]["tool_call"] == "FAIL"
    assert len(row["tries"]["tool_call"]) == run.ATTEMPTS
    # Without the tools the later multi_turn check fails too, and the row keeps its error.
    assert row["tries"]["tool_call"][-1]["error"] == run.TOOLS_UNUSED
    called = mode in ("badnote", "otherword")
    assert row["tries"]["tool_call"][0]["test_tools"] == {
        "get_word": called,
        "record_result": False,
    }


def test_the_test_tools_have_the_shapes_gateways_have_refused():
    tools = {tool["name"]: tool["inputSchema"] for tool in tool_server.TOOLS}

    assert tools["get_word"] == {"type": "object", "properties": {}}
    record = tools["record_result"]
    assert record["required"] == ["word"]
    assert record["properties"]["note"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
    for name in ("get_word", "record_result"):
        assert f"`{name}`" in run.TOOL_TASK
    assert f"`{tool_server.CLUE_TOOL}`" in run.MULTI_TURN_TASK


@pytest.mark.parametrize(
    ("tool", "arguments", "valid"),
    [
        ("get_word", {}, True),
        ("get_word", None, True),
        ("get_word", {"x": 1}, False),
        ("record_result", {"word": "w"}, True),
        ("record_result", {"word": "w", "note": None}, True),
        ("record_result", {"word": "w", "note": "n"}, True),
        ("record_result", {"word": "w", "note": 5}, False),
        ("record_result", {"note": "n"}, False),
        ("record_result", {"word": "w", "extra": 1}, False),
        ("record_result", "w", False),
        ("get_image", {}, True),
        ("get_image", {"x": 1}, False),
        ("other_tool", {}, False),
    ],
)
def test_the_test_server_logs_whether_each_call_fits_the_schema(tmp_path, tool, arguments, valid):
    log = tmp_path / "log.jsonl"
    image = tmp_path / "image.bin"
    image.write_bytes(tool_server.mask(tool_server.image_png("4821"), bytes.fromhex("a5")))
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "x"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    ]
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(run.TOOL_SERVER),
            "serve",
            "--word",
            "kiwi",
            "--log",
            str(log),
            "--image",
            str(image),
            "--image-key",
            "a5",
        ],
        input="".join(json.dumps(one) + "\n" for one in messages),
        capture_output=True,
        text=True,
        check=True,
    )

    replies = [json.loads(line) for line in result.stdout.splitlines()]
    assert [one["id"] for one in replies] == [1, 2, 3]
    assert replies[0]["result"]["protocolVersion"] == "x"
    assert [tool["name"] for tool in replies[1]["result"]["tools"]] == [
        "get_word",
        "record_result",
        "next_clue",
        "get_image",
    ]
    assert replies[2]["result"]["isError"] is not valid
    if valid and tool == "get_word":
        assert replies[2]["result"]["content"][0]["text"] == "kiwi"
    [entry] = [json.loads(line) for line in log.read_text().splitlines()]
    assert entry == {"tool": tool, "arguments": arguments, "valid": valid}


def test_only_a_record_of_the_served_word_counts(tmp_path):
    log = tmp_path / "log.jsonl"
    calls = [
        {"tool": "get_word", "arguments": {}, "valid": True},
        {"tool": "record_result", "arguments": {"word": "other"}, "valid": True},
        {"tool": "record_result", "arguments": {"word": "kiwi", "note": 5}, "valid": False},
    ]
    log.write_text("".join(json.dumps(one) + "\n" for one in calls) + "not json\n")

    assert run.used_test_tools("kiwi", log) == {"get_word": True, "record_result": False}
    assert run.used_test_tools("kiwi", tmp_path / "missing") == {
        "get_word": False,
        "record_result": False,
    }


@posix_only
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_multi_turn_passes_when_the_agent_walks_every_clue_to_the_token(launch, harness):
    code, [row], _, _ = launch(
        "works", "gpt-6-1-sol" if harness == "codex" else "claude-haiku-5-5", harness=harness
    )

    assert code == 0 and row["status"] == "PASS" and row["checks"]["multi_turn"] == "PASS"
    [attempt] = row["tries"]["multi_turn"]
    assert attempt["clue_hops"] == run.CLUE_HOPS


@posix_only
@pytest.mark.parametrize(
    ("mode", "hops", "error"),
    [
        ("skipclue", 1, "The agent passed 1 of the 3 clues to next_clue."),
        ("textonly", 0, "The agent passed 0 of the 3 clues to next_clue."),
        (
            "notoken",
            3,
            "The agent passed every clue to next_clue, but its final message didn't give the token.",
        ),
    ],
)
def test_multi_turn_fails_unless_every_clue_is_passed_on_and_the_token_given(
    launch, mode, hops, error
):
    code, [row], _, _ = launch(mode)

    assert row["checks"]["multi_turn"] == "FAIL" and row["status"] == "PARTIAL"
    tries = row["tries"]["multi_turn"]
    assert len(tries) == run.ATTEMPTS
    assert {attempt["clue_hops"] for attempt in tries} == {hops}
    assert tries[0]["error"] == error


@posix_only
@pytest.mark.parametrize(("harness", "reason"), [("claude", "end_turn"), ("codex", None)])
def test_streaming_passes_when_the_final_message_counts_to_the_end(launch, harness, reason):
    code, [row], _, _ = launch(
        "works", "gpt-6-1-sol" if harness == "codex" else "claude-haiku-5-5", harness=harness
    )

    assert code == 0 and row["status"] == "PASS" and row["checks"]["streaming"] == "PASS"
    # Codex reports no stop reason, so its answer alone is judged.
    [attempt] = row["tries"]["streaming"]
    assert attempt["stop_reason"] == reason


@posix_only
@pytest.mark.parametrize(
    ("mode", "reason", "error"),
    [
        ("shortcount", "end_turn", "The final message counted from 1 to 150 of 300."),
        (
            "cutoff",
            "max_tokens",
            "The answer was whole, but the harness reported the stop reason 'max_tokens', not "
            "'end_turn'.",
        ),
        (
            "nostop",
            None,
            "The answer was whole, but the harness reported no stop reason, not 'end_turn'.",
        ),
    ],
)
def test_streaming_fails_on_a_cut_off_answer_or_an_abnormal_stop(launch, mode, reason, error):
    code, [row], _, _ = launch(mode)

    assert row["checks"]["streaming"] == "FAIL" and row["status"] == "PARTIAL"
    tries = row["tries"]["streaming"]
    assert len(tries) == run.ATTEMPTS
    assert {attempt["stop_reason"] for attempt in tries} == {reason}
    assert tries[0]["error"] == error


@posix_only
def test_streaming_keeps_the_error_a_whole_answer_ended_in(launch):
    code, [row], _, _ = launch("counterror")

    assert row["checks"]["streaming"] == "FAIL"
    tries = row["tries"]["streaming"]
    assert all("The stream broke off." in attempt["error"] for attempt in tries)
    assert not any("The answer was whole" in attempt["error"] for attempt in tries)


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("Here are the numbers 1 to 300: " + " ".join(map(str, range(1, 301))), 300),
        (", ".join(map(str, range(1, 301))), 300),
        (" ".join(map(str, [*range(1, 40), *range(41, 301)])), 39),
        ("1 2 3 1 2 3 4 5", 5),
        ("Canberra", 0),
    ],
)
def test_counted_to_finds_the_longest_run_from_one(text, count):
    output = json.dumps({"type": "result", "is_error": False, "result": text})

    assert run.counted_to(output, SPECS["claude"]["answers"]) == count


def test_stop_reason_is_the_last_one_reported_or_none():
    spec = {"stop": {"where": {"type": "step_finish"}, "reason": "part.reason", "normal": ["stop"]}}
    steps = [
        {"type": "step_finish", "part": {"reason": reason}} for reason in ("tool-calls", "length")
    ]
    output = "\n".join(["noise", *map(json.dumps, steps)])

    assert run.stop_reason(output, spec) == "length" and not run.normal_stop(output, spec)
    assert run.stop_reason(output, {}) is None
    assert run.stop_reason('{"type": "text"}', spec) is None
    # Only a harness with no stop rule passes without a reason.
    assert not run.normal_stop('{"type": "text"}', spec) and run.normal_stop("", {})


@posix_only
def test_a_multi_turn_crash_keeps_the_agents_own_error(launch):
    code, [row], _, _ = launch("crashclue")

    assert row["checks"]["multi_turn"] == "FAIL"
    tries = row["tries"]["multi_turn"]
    assert {(attempt["kind"], attempt["clue_hops"]) for attempt in tries} == {("wrong result", 1)}
    assert "the agent fell over mid-chain" in tries[0]["error"]
    assert "clues to next_clue" not in tries[0]["error"]


def test_pi_reports_multi_turn_as_untested(monkeypatch, tmp_path):
    answer = pi_event(stopReason="stop", content=[{"type": "text", "text": "Canberra"}])
    row, launches = launch_result(monkeypatch, tmp_path, "pi", (0, answer, ""))

    assert row["checks"]["multi_turn"] == "NOT RUN" and row["tries"]["multi_turn"] == []
    assert "multi_turn: not tested, it needs the test MCP server." in row["reason"]
    assert not any("next_clue" in " ".join(argv) for argv in launches)


def read_png(png: bytes) -> tuple[int, int, bytes]:
    """Parse a PNG the standard way, checking each chunk's CRC: its size, and its gray pixels row
    by row with each row's filter byte removed."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    chunks, position = {}, 8
    while position < len(png):
        (length,) = struct.unpack(">I", png[position : position + 4])
        kind = png[position + 4 : position + 8]
        data = png[position + 8 : position + 8 + length]
        (crc,) = struct.unpack(">I", png[position + 8 + length : position + 12 + length])
        assert zlib.crc32(kind + data) == crc
        chunks[kind] = data
        position += 12 + length
    assert b"IEND" in chunks and chunks[b"IEND"] == b""
    width, height, depth, color, _, _, _ = struct.unpack(">IIBBBBB", chunks[b"IHDR"])
    assert (depth, color) == (8, 0)  # 8-bit grayscale
    stride = width + 1
    lines = zlib.decompress(chunks[b"IDAT"])
    assert len(lines) == height * stride and all(lines[row * stride] == 0 for row in range(height))
    return (
        width,
        height,
        b"".join(lines[row * stride + 1 : (row + 1) * stride] for row in range(height)),
    )


# Each digit as a person sketches it on a 3 by 5 grid, in each of its common written forms. The
# reader matches against these, not the server's own glyphs, so a picture that a reader can't
# make out fails even if the server and the test agree on it. The grid is coarse: a mirrored 3
# reads as 6 and a mirrored or upside-down 5 as 2, and 0, 8, a mirrored 1 and an upside-down 3
# look the same turned over.
DIGIT_FORMS = {
    "0": [("###", "#.#", "#.#", "#.#", "###")],
    "1": [(".#.", "##.", ".#.", ".#.", "###"), (".#.", "##.", ".#.", ".#.", ".#.")],
    "2": [("###", "..#", "###", "#..", "###"), ("###", "#.#", "..#", ".#.", "###")],
    "3": [("###", "..#", ".##", "..#", "###")],
    "4": [("#.#", "#.#", "###", "..#", "..#"), (".##", ".##", "#.#", "###", "..#")],
    "5": [("###", "#..", "###", "..#", "###")],
    "6": [("###", "#..", "###", "#.#", "###")],
    "7": [("###", "..#", "..#", ".#.", ".#.")],
    "8": [("###", "#.#", "###", "#.#", "###")],
    "9": [("###", "#.#", "###", "..#", "###")],
}


def read_digit(cells: list[float]) -> str:
    """The digit whose sketch best matches a 3 by 5 grid of ink shares, or ``?`` when none fits
    clearly better than the rest."""

    def fit(form: tuple[str, ...]) -> float:
        sketch = [float(mark == "#") for row in form for mark in row]
        mean_ink, mean_mark = sum(cells) / len(cells), sum(sketch) / len(sketch)
        ink = [share - mean_ink for share in cells]
        mark = [one - mean_mark for one in sketch]
        spread = math.sqrt(sum(one * one for one in ink) * sum(one * one for one in mark))
        return sum(a * b for a, b in zip(ink, mark, strict=True)) / spread if spread else 0.0

    ranked = sorted(((max(map(fit, forms)), digit) for digit, forms in DIGIT_FORMS.items()))
    (second, _), (best, digit) = ranked[-2:]
    return digit if best >= 0.65 and best - second >= 0.1 else "?"


def read_code(png: bytes, digits: int) -> str:
    """The digits a PNG shows, read left to right as black shapes on white paper, without the
    server's glyphs. Each shape is cut into a 3 by 5 grid and matched by its ink. Digits must not
    overlap side by side, since shapes are split at blank columns."""
    width, height, pixels = read_png(png)

    def ink(x: int, y: int) -> bool:
        return pixels[y * width + x] < 128

    # Any mark that isn't pure white counts, so soft edges stay with their shape and a tinted
    # page reads as one shape.
    def marked(x: int, y: int) -> bool:
        return pixels[y * width + x] < 255

    columns = [any(marked(x, y) for y in range(height)) for x in range(width)]
    shapes: list[tuple[int, int, int, int]] = []
    start = None
    for x, inked in enumerate([*columns, False]):
        if inked and start is None:
            start = x
        elif not inked and start is not None:
            rows = [y for y in range(height) if any(marked(spot, y) for spot in range(start, x))]
            shapes.append((start, x, rows[0], rows[-1] + 1))
            start = None
    assert len(shapes) == digits
    # The digits stand on one line at one height, with paper all round.
    assert max(top for *_, top, _ in shapes) - min(top for *_, top, _ in shapes) <= 4
    assert max(bottom for *_, bottom in shapes) - min(bottom for *_, bottom in shapes) <= 4
    assert all(
        left >= 20 and right <= width - 20 and top >= 20 and bottom <= height - 20
        for left, right, top, bottom in shapes
    )
    found = ""
    for left, right, top, bottom in shapes:
        across, down = right - left, bottom - top
        if down < 10:
            found += "?"
            continue
        if 3 * across < down:  # A bare upright stroke, too narrow to grid; it must run unbroken.
            fifths = [
                range(top + down * part // 5, top + down * (part + 1) // 5) for part in range(5)
            ]
            shares = [
                sum(ink(x, y) for y in ys for x in range(left, right)) / (across * len(ys))
                for ys in fifths
            ]
            found += "1" if min(shares) > 0.5 else "?"
            continue
        cells = []
        for row in range(5):
            for column in range(3):
                x0 = left + across * column // 3
                y0 = top + down * row // 5
                xs = range(x0, max(x0 + 1, left + across * (column + 1) // 3))
                ys = range(y0, max(y0 + 1, top + down * (row + 1) // 5))
                cells.append(sum(ink(x, y) for y in ys for x in xs) / (len(xs) * len(ys)))
        found += read_digit(cells)
    return found


def mirrored(png: bytes, *, across: bool) -> bytes:
    """The same picture turned over left to right (``across``) or top to bottom."""
    width, height, pixels = read_png(png)
    rows = [bytes(pixels[y * width : (y + 1) * width]) for y in range(height)]
    turned = [row[::-1] for row in rows] if across else rows[::-1]
    scanlines = zlib.compress(b"".join(b"\x00" + row for row in turned))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", scanlines)
        + chunk(b"IEND", b"")
    )


@pytest.mark.parametrize("code", ["4821", "9876", "0123456789"])
def test_get_image_draws_the_code_as_a_black_on_white_png(code):
    png = tool_server.image_png(code)

    assert read_code(png, len(code)) == code
    assert tool_server.image_png("4822") != tool_server.image_png("4821")
    # Black strokes with soft gray edges, not hard pixels: GPT models misread a blocky font.
    _, _, pixels = read_png(png)
    dark = sum(shade < 128 for shade in pixels)
    assert pixels.count(0) > 0.5 * dark
    assert sum(0 < shade < 255 for shade in pixels) > 0.05 * dark


@pytest.mark.parametrize(
    ("digit", "across"),
    [*((digit, True) for digit in "24679"), *((digit, False) for digit in "124679")],
)
def test_a_digit_drawn_turned_over_reads_as_no_digit(digit, across):
    png = mirrored(tool_server.image_png(digit), across=across)

    assert read_code(png, 1) == "?"


def test_the_masked_picture_hides_its_key():
    key = bytes.fromhex("0f1e2d3c4b5a69780f1e2d3c4b5a6978")
    png = tool_server.image_png("4821")
    masked = tool_server.mask(png, key)

    assert tool_server.mask(masked, key) == png
    # A PNG's first 16 bytes are always the same. Masked with a repeated key, they'd give it back,
    # and that key would unmask the whole file.
    guess = bytes(byte ^ other for byte, other in zip(masked[:16], png[:16], strict=True))
    assert bytes(byte ^ guess[index % 16] for index, byte in enumerate(masked)) != png


def test_no_two_digits_look_alike():
    def ink(digit):
        return {
            spot for spot, shade in enumerate(b"".join(tool_server.glyph(digit))) if shade < 128
        }

    # A digit drawn too close to another, say a 6 whose loop closes like a 0, would be misread by
    # any model, so each pair differs in a good share of its ink.
    for one, other in itertools.combinations("0123456789", 2):
        assert len(ink(one) ^ ink(other)) > 0.3 * min(len(ink(one)), len(ink(other))), (one, other)


def test_the_test_server_lists_and_answers_get_image(tmp_path):
    log = tmp_path / "log.jsonl"
    image = tmp_path / "image.bin"
    key = "0f1e2d3c4b5a6978"
    image.write_bytes(tool_server.mask(tool_server.image_png("4821"), bytes.fromhex(key)))
    get_image = {"name": "get_image", "arguments": {}}
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "x"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": get_image},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": get_image},
    ]
    serve = [
        sys.executable,
        "-I",
        str(run.TOOL_SERVER),
        "serve",
        "--word",
        "kiwi",
        "--log",
        str(log),
        "--image",
        str(image),
        "--image-key",
        key,
    ]

    def replies(sent: list[dict], argv: list[str] = serve) -> list[dict]:
        lines = "".join(json.dumps(one) + "\n" for one in sent)
        result = subprocess.run(argv, input=lines, capture_output=True, text=True, check=True)
        return [json.loads(line) for line in result.stdout.splitlines()]

    one_call = messages[:1] + messages[2:3]
    # The file on disk isn't a picture the agent could open instead of calling the tool, and
    # without the right key there's no picture to serve.
    assert not image.read_bytes().startswith(tool_server.PNG_SIGNATURE)
    [*_, wrong] = replies(one_call, [*serve[:-1], "00"])
    assert wrong["result"]["isError"] is True and image.exists()
    first = replies(messages)
    [listed] = [tool for tool in first[1]["result"]["tools"] if tool["name"] == "get_image"]
    assert listed["inputSchema"] == {"type": "object", "properties": {}}
    assert listed["annotations"]["readOnlyHint"] is True
    for answer in first[2:]:
        [picture] = answer["result"]["content"]
        assert answer["result"]["isError"] is False
        assert picture["type"] == "image" and picture["mimeType"] == "image/png"
        assert read_code(base64.b64decode(picture["data"]), 4) == "4821"
    # Once a call is answered the file is gone, so a server started after that has no picture.
    assert not image.exists()
    [*_, late] = replies(one_call)
    assert late["result"]["isError"] is True
    assert run.image_calls(log) == 2 and run.rejected_image_calls(log) == 2
    assert f"`{tool_server.IMAGE_TOOL}`" in run.IMAGE_TASK


def test_rejected_image_calls_counts_get_image_calls_the_server_refused(tmp_path):
    log = tmp_path / "log.jsonl"
    calls = [
        {"tool": "get_image", "arguments": {}, "valid": True},
        {"tool": "get_image", "arguments": {}, "valid": False},
        {"tool": "get_word", "arguments": {"x": 1}, "valid": False},
    ]
    # The last line was cut off mid-write, as when a server is killed.
    log.write_text("".join(json.dumps(one) + "\n" for one in calls) + '{"tool": "get_im')

    assert run.rejected_image_calls(log) == 1
    assert run.rejected_image_calls(tmp_path / "missing.jsonl") == 0


def test_image_calls_counts_only_valid_get_image_calls(tmp_path):
    log = tmp_path / "log.jsonl"
    calls = [
        {"tool": "get_image", "arguments": {}, "valid": True},
        {"tool": "get_image", "arguments": {"x": 1}, "valid": False},
        {"tool": "get_word", "arguments": {}, "valid": True},
    ]
    log.write_text("".join(json.dumps(one) + "\n" for one in calls))

    assert run.image_calls(log) == 1
    assert run.image_calls(tmp_path / "missing") == 0


@posix_only
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_image_tool_result_passes_when_the_agent_reads_the_code(launch, harness):
    code, [row], _, _ = launch(
        "works", "gpt-6-1-sol" if harness == "codex" else "claude-haiku-5-5", harness=harness
    )

    assert code == 0 and row["status"] == "PASS"
    assert row["checks"]["image_tool_result"] == "PASS"
    [attempt] = row["tries"]["image_tool_result"]
    assert attempt["image_calls"] == 1
    assert re.fullmatch(r"\d{4}", attempt["image_read"]) and "digit off" not in row["reason"]


@posix_only
def test_image_tool_result_passes_one_digit_off_and_says_what_it_read(launch):
    code, [row], _, _ = launch("nearcode")

    assert code == 0 and row["status"] == "PASS"
    assert row["checks"]["image_tool_result"] == "PASS"
    [attempt] = row["tries"]["image_tool_result"]
    note = re.fullmatch(
        r"image_tool_result: read (\d{4}) for (\d{4}) \(1 digit off\)\.", attempt["note"]
    )
    assert note and note[1] == attempt["image_read"] and note[1] != note[2]
    assert attempt["note"] in row["reason"]


@posix_only
@pytest.mark.parametrize(
    ("mode", "calls", "error"),
    [
        ("noimage", 0, re.escape("The agent didn't call get_image.")),
        ("nearnoimage", 0, re.escape("The agent didn't call get_image.")),
        (
            "refusedimage",
            0,
            r"The agent called get_image 1 time\(s\), but the test server refused each call.*",
        ),
        (
            "wrongcode",
            1,
            r"The agent called get_image, but its final message didn't give the code \d{4}: '\d{4}'",
        ),
        (
            "twocodes",
            1,
            r"The agent called get_image, but its final message gave 2 codes, not one: "
            r"'It is \d{4} or \d{4}\.'",
        ),
        (
            "shortcode",
            1,
            r"The agent called get_image, but its final message didn't give the code \d{4}: '\d{3}'",
        ),
    ],
)
def test_image_tool_result_fails_without_a_call_or_the_drawn_code(launch, mode, calls, error):
    code, [row], _, _ = launch(mode)

    assert row["checks"]["image_tool_result"] == "FAIL" and row["status"] == "PARTIAL"
    tries = row["tries"]["image_tool_result"]
    assert len(tries) == run.ATTEMPTS
    assert {attempt["image_calls"] for attempt in tries} == {calls}
    assert re.fullmatch(error, tries[0]["error"])


@posix_only
def test_image_tool_result_passes_when_the_harness_starts_the_server_twice(launch):
    code, [row], _, _ = launch("twostarts")

    assert row["checks"]["image_tool_result"] == "PASS"
    [attempt] = row["tries"]["image_tool_result"]
    # One call to each process, and the second, after the first served the picture and went,
    # still had it.
    assert attempt["image_calls"] == 2


@posix_only
def test_image_tool_result_keeps_the_error_its_turn_ended_in(launch):
    code, [row], _, _ = launch("imageerror")

    assert row["checks"]["image_tool_result"] == "FAIL"
    tries = row["tries"]["image_tool_result"]
    assert all("The stream broke off." in attempt["error"] for attempt in tries)
    assert not any("didn't give the code" in attempt["error"] for attempt in tries)


@posix_only
@pytest.mark.parametrize("listed", [True, False])
def test_only_a_model_listed_as_text_only_skips_image_tool_result(launch, monkeypatch, listed):
    # The stub model never calls get_image, as a text-only model would fail it.
    listing = {(None, "claude-haiku-5-5")} if listed else set()
    monkeypatch.setattr(run, "NO_IMAGE_INPUT", frozenset(listing))
    code, [row], _, _ = launch("noimage")

    if listed:
        assert row["checks"]["image_tool_result"] == "NOT RUN" and row["status"] == "PASS"
        assert row["tries"]["image_tool_result"] == []
        assert "image_tool_result: not tested, the model takes no image input." in row["reason"]
    else:
        assert row["checks"]["image_tool_result"] == "FAIL" and row["status"] == "PARTIAL"


def test_the_text_only_list_matches_only_exact_names_and_routes(monkeypatch):
    listing = {(None, "gpt-oss-20b"), ("bedrock_runtime", "openai.gpt-oss-20b-1:0")}
    monkeypatch.setattr(run, "NO_IMAGE_INPUT", frozenset(listing))
    route = run.External(
        "bedrock_runtime", "main.x.y", "openai.gpt-oss-20b-1:0", "chat_completions"
    )

    assert run.takes_no_image("gpt-oss-20b", None)
    assert not run.takes_no_image("gpt-oss-20b-vision", None)
    assert run.takes_no_image(route.model, route)
    # A system.ai name doesn't cover an external route, nor one provider's ID another's.
    assert not run.takes_no_image("gpt-oss-20b", run.External("openai", "s", "gpt-oss-20b", "x"))
    other = run.External("bedrock_mantle", "main.x.y", "openai.gpt-oss-20b-1:0", "chat_completions")
    assert not run.takes_no_image(other.model, other)


@posix_only
@pytest.mark.parametrize("on_the_list", [True, False], ids=["listed-route", "unlisted-route"])
def test_a_listed_external_route_skips_image_tool_result_in_the_run_and_status(
    listed, launch, monkeypatch, on_the_list
):
    # The stub model never calls get_image, as a text-only model would fail it.
    monkeypatch.setattr(run, "unlisted_provider_names", lambda gateway: set())
    route = {(HAIKU.provider, HAIKU.model)} if on_the_list else set()
    monkeypatch.setattr(run, "NO_IMAGE_INPUT", frozenset({(None, HAIKU.model), *route}))
    code, [row], _, _ = launch("noimage", provider="anthropic")

    assert row["provider_service"] == HAIKU.service
    if on_the_list:
        assert row["checks"]["image_tool_result"] == "NOT RUN" and row["status"] == "PASS"
        assert row["tries"]["image_tool_result"] == []
        assert "image_tool_result: not tested, the model takes no image input." in row["reason"]
    else:
        # The same name listed for system.ai doesn't cover a route nobody listed: it still runs.
        assert row["checks"]["image_tool_result"] == "FAIL" and row["status"] == "PARTIAL"


def test_every_text_only_model_cites_its_documentation():
    path = run.HERE / "image_input.json"
    entries = json.loads(path.read_text(encoding="utf-8"))["no_image_input"]

    keys = [(entry.get("provider"), entry["model"]) for entry in entries]
    assert len(set(keys)) == len(keys) and frozenset(keys) == run.NO_IMAGE_INPUT
    routes = {(one.provider, one.model) for one in run.EXTERNAL_MODELS}
    for entry in entries:
        if "provider" in entry:
            # An external route names its provider's exact model ID, as providers.json lists it.
            assert set(entry) - {"reason"} == {"provider", "model", "source"}
            assert (entry["provider"], entry["model"]) in routes, entry
            assert re.fullmatch(r"https://docs\.aws\.amazon\.com/bedrock/\S+", entry["source"]), (
                entry
            )
        else:
            assert set(entry) - {"reason"} == {"model", "source"}
            assert re.fullmatch(r"[a-z0-9][a-z0-9-]*", entry["model"]), entry
            assert re.fullmatch(r"https://docs\.databricks\.com/\S+#\S+", entry["source"]), entry
        if "reason" in entry:
            # It ends the row's sentence, which adds its own period.
            assert entry["reason"].strip() and not entry["reason"].endswith("."), entry


def test_a_text_only_entry_can_give_its_own_reason(monkeypatch):
    own = "the model won't take an image in a tool result"
    monkeypatch.setattr(run, "NO_IMAGE_REASONS", {(None, "grok-4-6"): own})

    assert run.no_image_reason("grok-4-6", None) == f"image_tool_result: not tested, {own}."
    assert run.no_image_reason("gpt-oss-20b", None) == run.NO_IMAGE_REASON
    # The reason belongs to its exact key, so the same name on a provider route doesn't get it.
    route = run.External("openai", "s", "grok-4-6", "x")
    assert run.no_image_reason("grok-4-6", route) == run.NO_IMAGE_REASON


@pytest.mark.parametrize(
    ("said", "read"),
    [
        ("The code is 9446.", "9446"),
        ("The code is 7446.", "7446"),
        ("The code is 7456.", None),
        ("The code is 944.", None),
        ("The code is 94460.", None),
        # A list of guesses is no answer, even with the code in it.
        ("It is 9446 or 7446.", None),
        ("The code is 9446, not 1234.", None),
        ("9446. The code is 9446.", "9446"),
        ("  9446\n", "9446"),
        ("", None),
    ],
)
def test_code_read_takes_one_code_exact_or_one_digit_off(said, read):
    output = json.dumps({"type": "result", "is_error": False, "result": said}) if said else ""

    assert run.code_read(output, SPECS["claude"]["answers"], "9446") == read


@posix_only
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_the_code_is_nowhere_the_agent_can_read_but_the_picture(launch, monkeypatch, harness):
    # A fixed code, so it can't collide with a date or port in the files by chance.
    monkeypatch.setattr(run.random, "randint", lambda low, high: 7193)
    code, [row], _, binaries = launch(
        "works", "gpt-6-1-sol" if harness == "codex" else "claude-haiku-5-5", harness=harness
    )

    assert row["checks"]["image_tool_result"] == "PASS"
    seen = json.loads((binaries / "image.json").read_text())
    # The stub read the code from the picture; the launch, its config and its files must not hold
    # it. Hex runs are skipped, since a random id can hold any four digits.
    alone = re.compile(rf"(?<![0-9a-f]){seen['drawn']}(?![0-9a-f])")
    visible = [*seen["args"], *seen["env"].values(), *seen["files"], *seen["files"].values()]
    assert seen["drawn"] == "7193"
    assert [text for text in visible if alone.search(text)] == []
    [server] = [
        json.loads(text) for path, text in seen["files"].items() if path.endswith(".stub-mcp.json")
    ]
    # The picture went once the call was answered, so the agent can't decode it after the fact.
    assert "--image-key" in server and seen["image_left"] is False


def test_pi_reports_image_tool_result_as_untested(monkeypatch, tmp_path):
    answer = pi_event(stopReason="stop", content=[{"type": "text", "text": "Canberra"}])
    row, launches = launch_result(monkeypatch, tmp_path, "pi", (0, answer, ""))

    assert row["checks"]["image_tool_result"] == "NOT RUN"
    assert row["tries"]["image_tool_result"] == []
    assert "image_tool_result: not tested, it needs the test MCP server." in row["reason"]
    assert not any("get_image" in " ".join(argv) for argv in launches)


def test_each_clue_leads_to_the_next_and_the_last_to_the_token(tmp_path):
    log = tmp_path / "log.jsonl"
    clues = ["clue-a", "clue-b", "clue-c", "token-d"]
    asked = ["clue-a", "clue-c", "clue-b", "clue-c", "token-d", "clue-x"]
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "x"}},
        *(
            {
                "jsonrpc": "2.0",
                "id": number,
                "method": "tools/call",
                "params": {"name": "next_clue", "arguments": {"clue": clue}},
            }
            for number, clue in enumerate(asked, start=2)
        ),
    ]
    command = [sys.executable, "-I", str(run.TOOL_SERVER), "serve", "--word", "kiwi"]
    result = subprocess.run(
        [*command, "--log", str(log), "--clues", ",".join(clues)],
        input="".join(json.dumps(one) + "\n" for one in messages),
        capture_output=True,
        text=True,
        check=True,
    )

    replies = [json.loads(line)["result"] for line in result.stdout.splitlines()][1:]
    texts = [reply["content"][0]["text"] for reply in replies]
    assert [reply["isError"] for reply in replies] == [False] * 4 + [True] * 2
    assert texts[:3] == [
        "The next clue is clue-b.",
        "The token is token-d.",
        "The next clue is clue-c.",
    ]
    assert [entry["hop"] for entry in map(json.loads, log.read_text().splitlines())] == [
        0,
        2,
        1,
        2,
        None,
        None,
    ]
    # The token and a made-up clue aren't clues the server handed out.
    assert run.clue_hops(log) == run.CLUE_HOPS


def test_clue_hops_counts_distinct_valid_hops(tmp_path):
    log = tmp_path / "log.jsonl"
    calls = [
        {"tool": "next_clue", "arguments": {"clue": "a"}, "valid": True, "hop": 0},
        {"tool": "next_clue", "arguments": {"clue": "a"}, "valid": True, "hop": 0},
        {"tool": "next_clue", "arguments": {"clue": "z"}, "valid": False, "hop": None},
        {"tool": "get_word", "arguments": {}, "valid": True},
    ]
    log.write_text("".join(json.dumps(one) + "\n" for one in calls))

    assert run.clue_hops(log) == 1
    assert run.clue_hops(tmp_path / "missing") == 0


def test_every_new_test_server_hands_out_fresh_clues(tmp_path):
    one, two = run.TestServer.new(tmp_path / "a"), run.TestServer.new(tmp_path / "b")

    assert len(one.clues) == run.CLUE_HOPS + 1 and one.token == one.clues[-1]
    assert not set(one.clues) & set(two.clues)
    assert one.argv()[-2:] == ["--clues", ",".join(one.clues)]


def test_every_new_test_server_draws_a_fresh_four_digit_code(tmp_path):
    servers = [run.TestServer.new(tmp_path / "log") for _ in range(20)]

    assert all(re.fullmatch(r"[1-9]\d{3}", server.code) for server in servers)
    assert len({server.code for server in servers}) > 1
    # The server gets the picture, never the code: its arguments are in the agent's config.
    argv = servers[0].argv()
    alone = re.compile(rf"(?<![0-9a-f]){servers[0].code}(?![0-9a-f])")
    assert "--code" not in argv and not any(alone.search(part) for part in argv)
    image = Path(argv[argv.index("--image") + 1])
    key = argv[argv.index("--image-key") + 1]
    assert image == servers[0].image and image.parent == tmp_path and key == servers[0].key
    assert not image.read_bytes().startswith(tool_server.PNG_SIGNATURE)
    png = tool_server.mask(image.read_bytes(), bytes.fromhex(key))
    assert read_code(png, 4) == servers[0].code
    assert len({server.key for server in servers}) == len(servers)


def test_every_harness_ug_can_add_an_mcp_server_to_gets_the_test_tools():
    def writable(harness):
        module = importlib.import_module(f"ucode.agents.{harness}")
        return harness in ("claude", "codex") or hasattr(module, "write_mcp_server_config")

    expected = {harness for harness in run.HARNESSES if writable(harness)}

    assert {harness for harness in run.HARNESSES if SPECS[harness].get("tool_server")} == expected
    assert "pi" not in expected
    allowed = SPECS["claude"]["command"][SPECS["claude"]["command"].index("--allowedTools") + 1]
    for tool in tool_server.TOOLS:
        assert f"mcp__{tool_server.NAME}__{tool['name']}" in allowed.split(",")


@posix_only
@pytest.mark.parametrize("harness", ["opencode", "kilo", "copilot", "antigravity"])
def test_the_test_server_is_added_through_ugs_own_config_writer(tmp_path, harness):
    home = tmp_path / "home"
    home.mkdir()
    server = [sys.executable, "-I", str(run.TOOL_SERVER), "serve", "--word", "kiwi", "--log", "x"]
    environment = {"HOME": str(home), "PATH": os.environ["PATH"], "UG_SKIP_OS_SETTINGS": "1"}
    subprocess.run(
        [sys.executable, str(run.TOOL_SERVER), "register", harness, "--", *server],
        env=environment,
        check=True,
        capture_output=True,
    )

    written = [
        path
        for path in home.rglob("*")
        if path.is_file() and str(run.TOOL_SERVER) in path.read_text()
    ]
    assert written, f"no {harness} config names the test server"
    assert tool_server.NAME in written[0].read_text()


def test_pi_says_its_tool_call_sent_no_mcp_tools(monkeypatch, tmp_path):
    answer = pi_event(stopReason="stop", content=[{"type": "text", "text": "Canberra"}])
    row, launches = launch_result(monkeypatch, tmp_path, "pi", (0, answer, ""))

    assert "tool_call sent no MCP tools: ug can't add an MCP server to pi." in row["reason"]
    assert not any("record_result" in " ".join(argv) for argv in launches)


@posix_only
def test_editing_the_test_instead_of_the_bug_fails_tool_call(launch):
    _, [row], _, _ = launch("cheats")

    assert row["checks"]["prompt"] == "PASS"
    assert row["checks"]["tool_call"] == "FAIL"
    # Only a pair that passes both checks is a PASS.
    assert row["status"] == "PARTIAL"
    assert row["reason"].startswith("tool_call: 3 tries, wrong result")


@posix_only
def test_a_failing_model_is_reported_without_private_details(launch):
    code, [row], public, _ = launch("broken")

    assert code == 0
    assert row["status"] == row["checks"]["prompt"] == "FAIL"
    assert [a["kind"] for a in row["tries"]["prompt"]] == ["wrong result"] * 3
    assert "failed" in row["error_excerpt"]
    for private in (TOKEN, "my-test-workspace", "unreleased", "secretmodel"):
        assert private not in public


@posix_only
def test_a_check_is_retried_with_growing_waits_until_it_passes(launch):
    _, [row], _, _ = launch("flaky")

    prompt = row["tries"]["prompt"]
    assert [a["outcome"] for a in prompt] == ["untested", "untested", "pass"]
    assert [a.get("kind") for a in prompt] == ["rate limit", "rate limit", None]
    assert row["checks"]["prompt"] == row["checks"]["tool_call"] == "PASS"
    assert 0 < launch.waits[0] < launch.waits[1]


@posix_only
def test_a_pair_that_is_always_rate_limited_is_not_reported_as_failing(launch):
    code, [row], _, _ = launch("busy")

    assert row["status"] == row["checks"]["prompt"] == "NOT RUN"
    assert len(row["tries"]["prompt"]) == 3 and row["tries"]["tool_call"] == []
    assert "Couldn't be tested" in row["reason"]
    assert code == 0


@posix_only
def test_a_mix_of_failures_and_outside_causes_is_untested(launch, monkeypatch):
    kinds = iter(["wrong result", "timeout", "wrong result"])
    monkeypatch.setattr(run, "classify", lambda *_: next(kinds))
    _, [row], _, _ = launch("busy")

    assert [a["outcome"] for a in row["tries"]["prompt"]] == ["fail", "untested", "fail"]
    assert row["checks"]["prompt"] == "NOT RUN"


@posix_only
def test_a_budget_error_on_one_model_skips_only_that_model(launch):
    code, rows, _, _ = launch("onebudget", "claude-haiku-5-5,gpt-6-1-sol")

    assert code == 0
    assert [row["status"] for row in rows] == ["NOT RUN", "PASS"]
    assert "not tested, budget" in rows[0]["reason"]
    assert len(rows[0]["tries"]["prompt"]) == 1


@posix_only
def test_a_second_budget_error_stops_the_run(launch):
    live = [*LIVE, ("brandnew-9", CHAT)]
    code, rows, public, _ = launch("budget", "all", live=live)

    assert code == 3
    assert [row["status"] for row in rows] == ["NOT RUN"] * 3
    assert sum(len(row["tries"]["prompt"]) for row in rows) == 2
    assert "has reached its limit" in public and "my-test-workspace" not in public


@posix_only
def test_a_budget_error_after_the_model_worked_stops_the_run(launch):
    code, rows, _, _ = launch("spent", "claude-haiku-5-5,gpt-6-1-sol")

    assert code == 3
    # The prompt passed but the tool call was never tested, so nothing is reported as partial.
    assert [row["checks"]["prompt"] for row in rows].count("PASS") == 1
    assert {row["status"] for row in rows} == {"NOT RUN"}
    assert any(row["tries"]["prompt"] == [] for row in rows)


@posix_only
def test_a_refused_login_stops_before_any_agent_starts(launch):
    code, rows, public, binaries = launch("works", login=(400, f"Invalid Token {TOKEN}"))

    assert code == 3 and rows == []
    assert "HTTP 400: Invalid Token" in public and TOKEN not in public
    assert not (binaries / "env.json").exists()


@pytest.mark.parametrize(
    ("code", "output", "expected"),
    [
        (124, "", "timeout"),
        (0, "Sydney", "wrong result"),
        (1, "Error: something broke", "wrong result"),
        (1, "API Error: 429 slow down", "rate limit"),
        (1, "error: unexpected status 503 Service Unavailable", "server error"),
        (
            1,
            'Error: {"code":"capacity_exceeded","message":"The service is temporarily unavailable."}',
            "server error",
        ),
        (1, "API Error: 400 unknown field", "rejection"),
        (1, "error: unexpected status 403 no access to this model", "rejection"),
        (1, "Error: read ECONNRESET", "network"),
        (1, "error: request timed out", "timeout"),
        (1, 'error: {"code": 400, "message": "API is not enabled for x"}', "rejection"),
        (1, "Budget 'x' has reached its limit", "budget"),
        (1, "wrote 500 lines\nError: crashed", "wrong result"),
    ],
)
def test_classify(code, output, expected):
    assert run.classify(code, output, ERRORS) == expected


@pytest.mark.parametrize(
    "event",
    [
        {"type": "result", "is_error": True, "result": "API Error: 400 bad field", "usage": {}},
        {"type": "error", "message": "API Error: 400 bad field"},
        {"type": "turn.failed", "error": {"message": "API Error: 400 bad field"}},
        {"type": "turn.failed", "error": "API Error: 400 bad field"},
    ],
)
def test_the_excerpt_is_the_agents_error_message(event):
    noise = json.dumps({"type": "item.completed", "item": {"text": "error " * 400}})
    output = f"Workspace\n{WORKSPACE}\n{json.dumps(event)}\n{noise}"

    assert run.excerpt(output, ERRORS) == "API Error: 400 bad field"
    assert run.classify(1, output, ERRORS) == "rejection"


@pytest.mark.parametrize(
    ("harness", "final"),
    [
        (
            "codex",
            {
                "type": "turn.failed",
                "error": {
                    "message": "We’re currently experiencing high demand, which may cause "
                    "temporary errors."
                },
            },
        ),
        (
            "codex",
            {
                "type": "error",
                "message": "Selected model is at capacity. Please try a different model.",
            },
        ),
        (
            "claude",
            {
                "type": "result",
                "is_error": True,
                "result": 'API Error: {"type":"error","error":{"type":"overloaded_error",'
                '"message":"Overloaded"}}',
            },
        ),
        ("copilot", {"type": "session.error", "data": {"message": "Overloaded"}}),
        ("opencode", {"type": "error", "error": {"data": {"message": "Overloaded"}}}),
        ("kilo", {"type": "error", "error": {"data": {"message": "Overloaded"}}}),
        (
            "pi",
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "stopReason": "error",
                    "errorMessage": "The model is overloaded. Please try again later.",
                },
            },
        ),
        (
            "antigravity",
            {"status": "ERROR", "error": "The model is overloaded. Please try again later."},
        ),
    ],
)
def test_an_overloaded_model_is_a_server_error_whatever_else_failed(harness, final):
    # An MCP server's sign-in failure earlier in the output carries its own 4xx; the agent's
    # final error, the one it gave up on, decides.
    output = "\n".join(
        [
            "ERROR rmcp::transport::worker: worker quit with fatal: HTTP 401 Unauthorized",
            'WARN codex_mcp_startup: MCP server unavailable reason="authentication required"',
            json.dumps(
                {
                    "type": "error",
                    "message": "Reconnecting... 1/5 (We’re currently experiencing high demand, "
                    "which may cause temporary errors.)",
                }
            ),
            json.dumps(final),
        ]
    )

    assert run.classify(1, output, SPECS[harness]["errors"]) == "server error"


def test_an_overloaded_retry_before_a_real_rejection_is_still_a_rejection():
    retry = {
        "type": "error",
        "message": "Reconnecting... 1/5 (We’re currently experiencing high demand)",
    }
    final = {
        "type": "turn.failed",
        "error": {"message": "BAD_REQUEST: The responses API is not enabled"},
    }
    output = f"{json.dumps(retry)}\n{json.dumps(final)}"

    assert run.classify(1, output, SPECS["codex"]["errors"]) == "rejection"


@pytest.mark.parametrize(
    "output",
    [
        # The runner puts stderr first, so a plain error there comes before stdout's events.
        "ERROR: HTTP 400 BAD_REQUEST: The responses API is not enabled\n"
        + json.dumps(
            {"type": "error", "message": "Reconnecting... 1/5 (experiencing high demand)"}
        ),
        json.dumps({"type": "error", "message": "Reconnecting... 1/5 (experiencing high demand)"})
        + "\nERROR: HTTP 400 BAD_REQUEST: The responses API is not enabled",
    ],
)
def test_a_retry_for_high_demand_is_not_the_error_the_agent_ended_on(output):
    assert run.classify(1, output, SPECS["codex"]["errors"]) == "rejection"


def test_a_warning_about_another_budget_does_not_hide_the_real_error():
    warning = {
        "type": "session.warning",
        "data": {
            "warningType": "skill_budget",
            "message": "17 of 46 skills exceeded the 15,000-character skill prompt budget",
        },
    }
    error = {"type": "session.error", "data": {"message": "HTTP 400 bad field"}}
    output = f"{json.dumps(warning)}\n{json.dumps(error)}"

    assert run.classify(1, output, SPECS["copilot"]["errors"]) == "rejection"


def test_claudes_error_list_is_read_when_there_is_no_result():
    event = {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "errors": ["API Error: 400 bad field", "second"],
    }
    output = json.dumps(event)

    assert run.excerpt(output, SPECS["claude"]["errors"]) == "API Error: 400 bad field\nsecond"
    assert run.classify(1, output, SPECS["claude"]["errors"]) == "rejection"


def test_summary_keeps_a_multi_line_error_in_one_table_cell():
    checks = {"prompt": "NOT RUN", "tool_call": "NOT RUN"}
    row = {"model": "m", "status": "NOT RUN", "checks": checks, "reason": "one\ntwo | three"}

    assert run.summary([row]).splitlines()[2:] == [
        r"| m | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | one two \| three |"
    ]


def test_an_agent_failure_without_a_message_says_so():
    assert run.excerpt("Launching", ERRORS) == "The agent printed no error."


@posix_only
@pytest.mark.parametrize(
    ("manifest", "newest", "warning"),
    [
        ('{"version": "2.1.358"}', "2.1.358", ""),
        (
            '{"version": "2.2.0"}',
            "2.2.0",
            "claude 2.2.0 is out; this run tested the pinned 2.1.358.",
        ),
        ('{"version": "2.1.99"}', "2.1.99", ""),
        ('{"version": "::error::x"}', None, "Couldn't check for a newer claude release."),
        ("<html>", None, "Couldn't check for a newer claude release."),
        (
            http.client.IncompleteRead(b"{"),
            None,
            "Couldn't check for a newer claude release.",
        ),
    ],
)
def test_a_pinned_agent_reports_a_newer_release(
    launch, monkeypatch, tmp_path, manifest, newest, warning
):
    spec = {**SPECS["claude"], "release_manifest": "https://releases.example/latest.json"}
    (tmp_path / "claude.json").write_text(json.dumps(spec))
    monkeypatch.setattr(run, "SPECS", tmp_path)

    def urlopen(url, timeout):
        if isinstance(manifest, Exception):
            raise manifest
        return io.BytesIO(manifest.encode())

    monkeypatch.setattr(run.urllib.request, "urlopen", urlopen)
    code, [row], public, _ = launch("works")

    assert (code, row["status"]) == (0, "PASS")
    summary = json.loads((tmp_path / "out/claude-summary.json").read_text())
    assert summary.get("newest_version") == newest
    assert [line for line in public.splitlines() if line.startswith("::warning::")] == (
        [f"::warning::{warning}"] if warning else []
    )


@posix_only
def test_setup_failures_are_not_blamed_on_the_model(launch, monkeypatch):
    real = run.run_command

    def fail_setup(argv, *args):
        return (1, "", "Error: no config") if argv[1] == "configure" else real(argv, *args)

    monkeypatch.setattr(run, "run_command", fail_setup)
    code, [row], _, _ = launch("works")

    assert code == 1
    assert row["status"] == "NOT RUN"
    assert {a["kind"] for a in row["tries"]["prompt"]} == {"install"}


@posix_only
def test_a_new_model_is_tested_as_soon_as_it_is_live_and_documented(launch, tmp_path):
    live = [*LIVE, ("brandnew-9", CHAT)]
    code, rows, public, _ = launch("works", "all", live=live)

    assert code == 0
    assert [row["model"] for row in rows] == [
        "system.ai.brandnew-9",
        "system.ai.claude-haiku-5-5",
        "system.ai.gpt-6-1-sol",
    ]
    summary = json.loads((tmp_path / "out/claude-summary.json").read_text())
    assert (summary["discovered"], summary["tested"]) == (4, 3)
    assert summary["skipped_not_public"] == 1 and summary["request_id"] == "req-1"
    # The live model that isn't in the docs is only counted.
    assert "secretmodel" not in public and "some-embedder" not in public


@posix_only
@pytest.mark.parametrize("docs", ["", "<html>redesigned</html>", "`databricks-claude-haiku-5-5`"])
def test_unreadable_docs_stop_the_run_without_naming_models(launch, docs):
    code, rows, public, binaries = launch("works", "all", docs=docs)

    assert code == 3 and rows == []
    assert "public model docs" in public
    assert not any(name in public for name, _ in LIVE)
    assert not (binaries / "env.json").exists()


@posix_only
@pytest.mark.parametrize("name", ["secretmodel-7", "never-heard-of-it-1", "some-embedder-2"])
def test_a_requested_model_that_cannot_be_named_is_refused_unprinted(launch, name):
    code, rows, public, _ = launch("works", f"claude-haiku-5-5,{name}")

    assert code == 3 and rows == []
    assert "1 requested model(s)" in public and name not in public


def test_docs_failure_is_a_setup_error(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(run.urllib.request, "urlopen", fail)
    with pytest.raises(run.SetupError):
        run.fetch_docs()


def test_families_run_picks_the_newest_model_of_each_family():
    models = """gpt-5-6-sol gpt-6-3-astra gpt-6-luna gpt-oss-120b gpt-oss-20b kimi-k3 kimi-k3-1-pro
        kimi-k3-1-pro-fast deepseek-v4-1-flash-1017 deepseek-v4-1-flash-1214 claude-opus-5
        claude-opus-5-6 claude-haiku-5-5 qwen3-next-80b qwen35-122b glm-5-4 glm-10""".split()

    assert run.select_models("", models) == [
        "claude-haiku-5-5",
        "claude-opus-5-6",
        "deepseek-v4-1-flash-1214",
        "glm-10",
        "gpt-6-3-astra",
        "gpt-oss-120b",
        "kimi-k3-1-pro",
        "qwen35-122b",
    ]


def test_live_models_come_from_ugs_discovery(monkeypatch, capsys):
    from ucode import databricks

    entries = [databricks.ModelServiceEntry("system.ai.brandnew-9", CHAT)]

    def listing(workspace, token):
        print("system.ai.secretmodel-7")
        return entries, None

    monkeypatch.setattr(databricks, "list_model_service_entries", listing)
    assert run.list_live_models(WORKSPACE, TOKEN) == [("brandnew-9", CHAT)]
    assert capsys.readouterr().out == ""

    monkeypatch.setattr(
        databricks, "list_model_service_entries", lambda *_: ([], "HTTP 403 Forbidden: secret")
    )
    with pytest.raises(run.SetupError, match=r"\(HTTP 403\)"):
        run.list_live_models(WORKSPACE, TOKEN)


BUDGET_ERROR = 'Budget "team one-a" (0123-b) has reached its limit of $0. Use a different budget.'
WRAPPED = json.dumps({"message": BUDGET_ERROR, "details": [{"reason": "BUDGET_EXCEEDED"}]})


@pytest.mark.parametrize(
    "error",
    [
        BUDGET_ERROR,
        WRAPPED,
        json.dumps(WRAPPED),
        json.dumps(json.dumps(WRAPPED)),
        'Budget "the "team one-a" budget" (0123-b) has reached its limit of $0.',
        "budget 'team one-a' has been exceeded",
        'The request exceeded budget "team one-a".',
        '{"budget_name": "team one-a", "limit": 0}',
    ],
)
def test_a_budget_name_is_never_published(error):
    text = run.scrub(error, WORKSPACE, TOKEN, PUBLIC)

    assert "team" not in text and "<name>" in text
    if "0123-b" in error:
        assert "0123-b" not in text and "has reached its limit of $0" in text


@pytest.mark.parametrize(
    "text",
    [
        "Thinking budget is not supported for this model. Use thinking level instead.",
        "17 of 46 skills exceeded the 15,000-character skill prompt budget",
        "Budget exceeded",
        "prompt budget of 15,000 characters was exceeded",
    ],
)
def test_errors_without_a_budget_name_are_unchanged(text):
    assert run.scrub(text, WORKSPACE, TOKEN, PUBLIC) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"token {TOKEN} refused", "token <token> refused"),
        ("GET my-test-workspace.cloud.databricks.com/x", "GET <workspace>/x"),
        ("see https://internal.example/a?b=c now", "see <url> now"),
        ("unknown model system.ai.secret-model-9", "unknown model <model>"),
        ("databricks-claude-secret-9 is down", "<model> is down"),
        ("system.ai.claude-haiku-5-5 is down", "system.ai.claude-haiku-5-5 is down"),
        ("gpt-6.1-sol and gpt-9.9-secret", "gpt-6.1-sol and <model>"),
        ("someone@example.com lacks access", "<email> lacks access"),
        ("service main.private.endpoint-one failed", "service <name> failed"),
        ("request 0123456789abcdef0123 failed", "request <id> failed"),
        ("cannot open /home/someone/file.txt", "cannot open <path>"),
        ("roles must alternate user/assistant/user", "roles must alternate user/assistant/user"),
    ],
)
def test_scrub(text, expected):
    assert run.scrub(text, WORKSPACE, TOKEN, PUBLIC) == expected


def codex_message(kind):
    return {"type": "item.completed", "item": {"type": kind, "text": "Canberra"}}


CLAUDE_ANSWER = {"type": "result", "is_error": False, "result": "Canberra."}
OPENCODE_ANSWER = [
    {"type": "step_start", "part": {"type": "step-start"}},
    {"type": "text", "part": {"type": "text", "text": "Canberra"}},
    {"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}},
]


@pytest.mark.parametrize(
    ("harness", "events", "expected"),
    [
        ("claude", [CLAUDE_ANSWER], True),
        ("claude", [{"type": "result", "is_error": True, "result": "Canberra."}], False),
        ("claude", [CLAUDE_ANSWER, {"type": "result", "is_error": True, "result": ""}], False),
        ("claude", [CLAUDE_ANSWER, {"type": "result", "is_error": True}], False),
        ("claude", [{**CLAUDE_ANSWER, "result": "Sydney"}], False),
        ("codex", [codex_message("agent_message")], True),
        ("codex", [codex_message("user_message")], False),
        ("opencode", OPENCODE_ANSWER, True),
        ("kilo", OPENCODE_ANSWER, True),
        ("kilo", [*OPENCODE_ANSWER, {"type": "error", "error": {}}], False),
        ("antigravity", [{"status": "SUCCESS", "response": "Canberra"}], True),
        ("antigravity", [{"status": "ERROR", "error": "", "response": "Canberra"}], False),
    ],
)
def test_answered(harness, events, expected):
    output = "\n".join(["not json", *map(json.dumps, events)])
    passed = run.answered(output, SPECS[harness]["answers"]) and not run.ended_in_error(
        output, SPECS[harness]
    )
    assert passed is expected


@pytest.mark.parametrize("harness", run.HARNESSES)
def test_every_harness_file_is_complete(harness):
    spec = SPECS[harness]
    command = " ".join(spec["command"])

    assert spec["command"][:2] == ["ug", harness]
    assert "{model}" in command and "{prompt}" in command
    assert spec["answers"] and spec["errors"]
    for rule in spec["answers"] + spec["errors"]:
        assert set(rule) == {"where", "text"} and rule["where"]
    requests = [spec["direct"]] if "path" in spec["direct"] else list(spec["direct"].values())
    for request in requests:
        assert request["path"].startswith("/ai-gateway/")
        assert "{prompt}" in json.dumps(request["body"])
        assert "{model}" in request["path"] + json.dumps(request["body"])
    # No model list belongs here: names come from discovery and ug's naming rules.
    assert "system.ai." not in json.dumps(spec)


OFFER_REFUSALS = {
    "opencode": "ERROR OpenCode model 'system.ai.gpt-6-1-sol' is\nnot configured. Choose another.",
    "kilo": "ERROR Kilo model 'system.ai.gpt-6-1-sol' is not\n configured. Choose another.",
    "antigravity": "ERROR Antigravity model\n'system.ai.gpt-6-1-sol' is not configured. Available: x",
    "copilot": "ERROR Model 'system.ai.gpt-6-1-sol' isn't\navailable in ug copilot. Available models:",
    "pi": "ERROR Pi model 'system.ai.gpt-6-1-sol' is not\nconfigured: it isn't a chat model. Run",
}


def stub_launches(monkeypatch, result):
    """Make every launch, after a good setup, give ``result``; return the list they're added to."""
    launches = []

    def command(argv, *_args):
        if argv[1] == "configure" or argv[2:3] == ["register"]:
            return 0, "", ""
        launches.append(argv)
        return result

    monkeypatch.setattr(run, "run_command", command)
    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    return launches


def stub_runner(tmp_path, harness, **options):
    environ = {"UCODE_TEST_WORKSPACE": WORKSPACE, "DATABRICKS_BEARER": TOKEN}
    gateway = run.Gateway(environ, tmp_path / "token")
    return run.Runner(harness, gateway, tmp_path, PUBLIC, {}, **options)


def launch_result(
    monkeypatch,
    tmp_path,
    harness,
    result,
    gateway_reply=(200, "{}"),
    login_reply=(200, "{}"),
    **options,
):
    """One row for a harness whose launch, after a good setup, gives ``result``."""
    launches = stub_launches(monkeypatch, result)
    monkeypatch.setattr(
        run.Gateway, "request", lambda self, path, body=None: gateway_reply if body else login_reply
    )
    return stub_runner(tmp_path, harness, **options).case("gpt-6-1-sol"), launches


REAL_MANAGED_MODELS = run.managed_models


@pytest.fixture(autouse=True)
def no_managed_config(monkeypatch):
    """Most workspaces here have no managed coding-agent config, and none is read over the network."""
    monkeypatch.setattr(run, "managed_models", lambda workspace, token, harness: None)


@pytest.mark.parametrize(
    "error",
    [
        "ERROR Your workspace's managed config doesn't enable OpenCode. Enabled: Claude Code,\n"
        "Codex. Run `ug agents add opencode` to use it self-managed.",
    ],
)
def test_a_launch_the_managed_config_stops_is_not_run_and_not_retried(monkeypatch, tmp_path, error):
    row, launches = launch_result(monkeypatch, tmp_path, "opencode", (1, "", error))

    assert row["status"] == "NOT RUN"
    assert row["reason"] == "prompt: not tested, the workspace's managed config doesn't allow it."
    assert [(t["outcome"], t["kind"]) for t in row["tries"]["prompt"]] == [
        ("untested", "managed config")
    ]
    assert len(launches) == 1
    assert run.untestable(row)


def test_a_launch_ug_cannot_list_the_managed_sources_for_is_not_run_and_not_the_admins_choice(
    monkeypatch, tmp_path
):
    error = (
        "! Could not expand managed model source main.team.service.* (HTTP 503);\n"
        "check service access and compatible models, then retry.\nERROR Could not expand managed\n"
        "model sources (main.team.service.*); refusing to fall back to workspace discovery."
    )
    row, launches = launch_result(monkeypatch, tmp_path, "opencode", (1, "", error))

    assert row["status"] == "NOT RUN"
    assert (
        row["reason"] == "prompt: not tested, ug couldn't list the managed config's model sources."
    )
    assert {(t["outcome"], t["kind"]) for t in row["tries"]["prompt"]} == {
        ("untested", "managed listing")
    }
    assert len(launches) == run.ATTEMPTS
    assert run.untestable(row)


def test_a_setup_ug_cannot_list_the_managed_sources_for_is_not_run(monkeypatch, tmp_path):
    def command(argv, *_args):
        if argv[1] == "configure":
            return (
                1,
                "",
                (
                    "ERROR None of the coding agents enabled by your workspace configuration are "
                    "available on this workspace. Claude Code: Could not expand managed model "
                    "sources (main.team.service.*: HTTP 403 Forbidden). Check service access and "
                    "compatible models, then retry."
                ),
            )
        raise AssertionError("the agent was launched")

    monkeypatch.setattr(run, "run_command", command)
    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(run.Gateway, "request", lambda self, path, body=None: (200, "{}"))
    row = stub_runner(tmp_path, "claude").case("gpt-6-1-sol")

    assert row["status"] == "NOT RUN"
    assert {t["kind"] for t in row["tries"]["prompt"]} == {"managed listing"}


def test_a_warning_about_one_managed_source_does_not_hide_a_real_failure(monkeypatch, tmp_path):
    error = (
        "! Could not expand managed model source main.team.service.*; using the list from the last "
        'configure.\nError: 400 {"message": "bad field"}'
    )
    row, launches = launch_result(monkeypatch, tmp_path, "opencode", (1, "", error))

    assert row["status"] == "FAIL"
    assert len(launches) == run.ATTEMPTS


@pytest.mark.parametrize(
    "read",
    [
        pytest.param(RuntimeError("network error"), id="raises"),
        pytest.param(FetchedManagedConfig(None, None), id="no config"),
        pytest.param(FetchedManagedConfig(None, "HTTP 503"), id="failed read"),
        pytest.param(
            FetchedManagedConfig({"enabled_agents": {"copilot": {}}}, None), id="no model list"
        ),
    ],
)
def test_a_refusal_stays_not_supported_unless_the_managed_config_lists_other_models(
    monkeypatch, tmp_path, read
):
    def get_managed_config(workspace, token):
        if isinstance(read, Exception):
            raise read
        return read

    monkeypatch.setattr(run, "managed_models", REAL_MANAGED_MODELS)
    monkeypatch.setattr(managed_config, "get_managed_config", get_managed_config)
    row, _ = launch_result(monkeypatch, tmp_path, "copilot", (1, "", OFFER_REFUSALS["copilot"]))

    assert row["status"] == "NOT SUPPORTED"


def test_a_model_left_out_of_the_managed_list_is_found_as_ug_reads_the_config(
    monkeypatch, tmp_path
):
    manifest = {
        "enabled_agents": {
            "copilot": {"model_config": {"sources": ["system.ai.claude-sonnet-5-5"]}}
        }
    }
    monkeypatch.setattr(run, "managed_models", REAL_MANAGED_MODELS)
    monkeypatch.setattr(
        managed_config,
        "get_managed_config",
        lambda workspace, token: FetchedManagedConfig(manifest, None),
    )
    row, _ = launch_result(monkeypatch, tmp_path, "copilot", (1, "", OFFER_REFUSALS["copilot"]))

    assert row["status"] == "NOT RUN"
    assert [t["kind"] for t in row["tries"]["prompt"]] == ["managed config"]


@pytest.mark.parametrize(
    ("allowed", "status", "kind"),
    [
        (["system.ai.claude-sonnet-5-5", "main.team.service.*"], "NOT RUN", "managed config"),
        (["system.ai.gpt-6-1-sol"], "NOT SUPPORTED", "not offered"),
        (["system.ai.*"], "NOT SUPPORTED", "not offered"),
        (None, "NOT SUPPORTED", "not offered"),
    ],
)
def test_a_refusal_is_not_run_only_when_the_managed_config_left_the_model_out(
    monkeypatch, tmp_path, allowed, status, kind
):
    read = []

    def models(workspace, token, harness):
        read.append(harness)
        return allowed

    monkeypatch.setattr(run, "managed_models", models)
    refusal = OFFER_REFUSALS["copilot"]
    row, _ = launch_result(monkeypatch, tmp_path, "copilot", (1, "", refusal))

    assert row["status"] == status
    assert [t["kind"] for t in row["tries"]["prompt"]] == [kind]
    assert read == ["copilot"]


@pytest.mark.parametrize("harness", OFFER_REFUSALS)
def test_a_model_ug_does_not_offer_is_not_supported_and_not_retried(monkeypatch, tmp_path, harness):
    row, launches = launch_result(monkeypatch, tmp_path, harness, (1, "", OFFER_REFUSALS[harness]))

    assert row["status"] == "NOT SUPPORTED" and row["suspected_layer"] == "ug"
    assert row["reason"] == f"ug doesn't offer this model for {harness}."
    assert [(t["outcome"], t["kind"]) for t in row["tries"]["prompt"]] == [
        ("untested", "not offered")
    ]
    assert len(launches) == 1


@pytest.mark.parametrize(
    "error",
    [
        "ERROR Workspace is not configured. Run `ug configure` first.",
        "ERROR OpenCode model 'system.ai.another-model' is not configured.",
        "ERROR OpenCode crashed: model settings are not configured correctly",
        'Error: 400 {"message": "model system.ai.gpt-6-1-sol is not supported"}',
    ],
)
def test_any_other_launch_error_still_counts_as_a_failure(monkeypatch, tmp_path, error):
    row, launches = launch_result(monkeypatch, tmp_path, "opencode", (1, "", error))

    assert row["status"] == "FAIL"
    assert len(launches) == run.ATTEMPTS


def pi_event(**message) -> str:
    return json.dumps({"type": "message_end", "message": {"role": "assistant", **message}})


@pytest.mark.parametrize(
    ("error", "kind", "status"),
    [
        ('400 {"message": "bad field"}', "rejection", "FAIL"),
        ('429 {"message": "slow down"}', "rate limit", "NOT RUN"),
        ('503 {"message": "try later"}', "server error", "NOT RUN"),
        ("Budget 'x' has reached its limit", "budget", "NOT RUN"),
    ],
)
def test_a_gateway_error_is_judged_even_when_the_agent_exits_0(
    monkeypatch, tmp_path, error, kind, status
):
    output = pi_event(stopReason="error", errorMessage=error)
    row, _ = launch_result(monkeypatch, tmp_path, "pi", (0, output, ""))

    assert row["status"] == status
    assert {t["kind"] for t in row["tries"]["prompt"]} == {kind}
    assert row["tries"]["prompt"][0]["exit_code"] == 0


def test_pi_is_launched_with_the_plain_name_and_a_failure_is_diagnosed(monkeypatch, tmp_path):
    output = pi_event(stopReason="error", errorMessage='400 {"message": "bad field"}')
    row, launches = launch_result(monkeypatch, tmp_path, "pi", (0, output, ""))

    assert launches
    for argv in launches:
        assert argv[argv.index("--model") + 1] == "system.ai.gpt-6-1-sol"
    assert row["status"] == "FAIL"
    assert "The gateway accepted a small direct request" in row["reason"]


def test_a_plain_name_pi_does_not_know_is_a_failure(monkeypatch, tmp_path):
    error = (
        'Error: Model "system.ai.gpt-6-1-sol" not found. Use --list-models to see available models.'
    )
    row, _ = launch_result(monkeypatch, tmp_path, "pi", (1, "", error))

    assert row["status"] == "FAIL"


def test_an_error_the_agent_recovered_from_does_not_count(monkeypatch, tmp_path):
    answer = pi_event(stopReason="stop", content=[{"type": "text", "text": "Canberra"}])
    output = "\n".join([pi_event(stopReason="error", errorMessage='429 {"a": 1}'), answer])
    row, _ = launch_result(monkeypatch, tmp_path, "pi", (0, output, ""))

    assert row["checks"]["prompt"] == "PASS"


def test_an_error_without_a_message_after_an_answer_is_a_failure(monkeypatch, tmp_path):
    events = [CLAUDE_ANSWER, {"type": "result", "is_error": True, "result": ""}]
    output = "\n".join(json.dumps(event) for event in events)
    row, _ = launch_result(monkeypatch, tmp_path, "claude", (0, output, ""))

    assert row["status"] == "FAIL"
    assert row["error_excerpt"] == "The agent reported an error without a message."


@pytest.mark.parametrize(
    "result",
    [(1, "Error: something broke", ""), (0, json.dumps({"type": "result", "is_error": True}), "")],
    ids=["nonzero exit", "error event with exit 0"],
)
def test_a_login_that_stops_working_is_not_blamed_on_the_model(monkeypatch, tmp_path, result):
    refused = (401, "expired")
    row, launches = launch_result(monkeypatch, tmp_path, "claude", result, login_reply=refused)

    assert row["status"] == "NOT RUN"
    assert "login error: HTTP 401: expired" in row["reason"]
    assert [one["kind"] for one in row["tries"]["prompt"]] == ["login"] * len(launches)


def test_a_budget_error_the_agent_hides_is_not_a_failure(monkeypatch, tmp_path):
    hidden = (1, "", "Error: Authentication failed with provider (HTTP 403).")
    refusal = (403, json.dumps({"message": BUDGET_ERROR}))
    row, launches = launch_result(monkeypatch, tmp_path, "copilot", hidden, refusal)

    assert row["status"] == row["checks"]["prompt"] == "NOT RUN"
    assert row["reason"] == "prompt: not tested, budget."
    assert "has reached its limit of $0" in row["error_excerpt"]
    assert "team one-a" not in json.dumps(row)
    assert len(launches) == run.ATTEMPTS


@pytest.mark.parametrize(
    ("reply", "layer", "reason"),
    [
        ((200, "{}"), "", "The gateway accepted a small direct request"),
        ((400, "{}"), "gateway", "The gateway refused a small direct request"),
    ],
)
def test_a_failure_says_whether_the_gateway_also_refused_a_direct_request(
    monkeypatch, tmp_path, reply, layer, reason
):
    crash = (1, "Error: something broke", "")
    row, _ = launch_result(monkeypatch, tmp_path, "claude", crash, reply)

    assert (row["status"], row["suspected_layer"]) == ("FAIL", layer)
    assert reason in row["reason"]


COPILOT_ANSWER = {"type": "assistant.message", "data": {"content": "Canberra"}}


def test_copilot_status_events_after_the_answer_are_not_errors(monkeypatch, tmp_path):
    events = [
        COPILOT_ANSWER,
        {"type": "model.call_final_result", "data": {"result": "success"}},
        {"type": "result", "data": {}},
    ]
    output = "\n".join(json.dumps(event) for event in events)
    row, _ = launch_result(monkeypatch, tmp_path, "copilot", (0, output, ""))

    assert row["checks"]["prompt"] == "PASS"


def test_a_copilot_gateway_error_is_classified_from_its_bare_status(monkeypatch, tmp_path):
    error = {"type": "session.error", "data": {"message": '400 {"message": "bad field"}'}}
    row, _ = launch_result(monkeypatch, tmp_path, "copilot", (1, json.dumps(error), ""))

    assert row["status"] == "FAIL"
    assert {one["kind"] for one in row["tries"]["prompt"]} == {"rejection"}


def test_antigravitys_build_has_a_checksum_in_the_repository():
    from scripts.run_integration import antigravity_expected_sha512

    text = (ROOT / ".github/workflows/antigravity-model-compatibility.yml").read_text()
    build = re.search(r"package: (\S+)", text).group(1)

    assert len(antigravity_expected_sha512(build, "linux", "x86_64", None)) == 128


def test_events_are_read_by_nested_path_and_content_lists():
    rules = [
        {"where": {"type": "message_end", "message.role": "assistant"}, "text": "message.content"}
    ]
    parts = [{"type": "thinking", "thinking": "?"}, {"type": "text", "text": "Canberra"}]
    lines = [
        json.dumps({"type": "message_end", "message": {"role": role, "content": content}})
        for role, content in (("user", [{"type": "text", "text": "Sydney?"}]), ("assistant", parts))
    ]

    assert run.read_events("\n".join([*lines, "[1]", "noise"]), rules) == ["Canberra"]


def test_an_agent_older_than_ug_supports_is_a_setup_error(monkeypatch):
    from ucode.agents import claude

    result = run.subprocess.CompletedProcess([], 0, "1.0.0 (Claude Code)", "")
    monkeypatch.setattr(run.subprocess, "run", lambda *args, **kwargs: result)
    monkeypatch.setattr(claude, "minimum_version_error", lambda: "too old")

    with pytest.raises(run.SetupError, match="^too old$"):
        run.installed_version("claude")


def test_only_the_final_message_is_graded():
    messages = [
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}}
        for text in ("Is it Canberra?", "Sydney")
    ]
    lines = [json.dumps(message) for message in messages]

    assert not run.answered("\n".join(lines), ANSWERS)
    assert run.answered("\n".join(reversed(lines)), ANSWERS)


def test_an_unknown_response_model_is_never_published():
    gateway = run.Gateway.__new__(run.Gateway)
    runner = run.Runner("claude", gateway, ROOT, PUBLIC, {})

    assert runner.public_model("system.ai.gpt-6-1-sol[1m]") == "system.ai.gpt-6-1-sol[1m]"
    assert runner.public_model("vendor/unreleased") == "<model>"
    assert runner.public_model("codename") == "<model>"


@pytest.mark.parametrize("name", ["secretmodel-7", "SecretModel 7", "secretmodel.7"])
def test_live_names_that_are_not_public_are_scrubbed_in_any_spelling(name):
    text = run.scrub(f"{name} failed", WORKSPACE, TOKEN, PUBLIC, {"secretmodel-7"})

    assert text == "<model> failed"


@posix_only
@pytest.mark.parametrize("padding", [260, 275, 285, 295, 299])
def test_a_token_in_a_login_error_is_never_cut_in_half(launch, padding):
    _, _, public, _ = launch("works", login=(401, "x" * padding + " " + TOKEN))

    assert TOKEN[:6] not in public


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ((200, '{"status": "completed"}'), "accepted"),
        ((200, '{"status": "failed", "error": {"message": "x"}}'), "refused"),
        ((200, "not json"), "refused"),
        ((200, "[]"), "refused"),
        ((200, '"text"'), "refused"),
        ((400, "{}"), "refused"),
        ((403, "{}"), "refused"),
        ((403, json.dumps({"message": BUDGET_ERROR})), "budget"),
    ],
)
def test_direct_call_checks_the_response_not_only_its_status(response, expected):
    gateway = run.Gateway.__new__(run.Gateway)
    gateway.request = lambda path, body: response

    assert run.Runner("codex", gateway, ROOT, PUBLIC, {}).direct_call("gpt-6-1-sol")[0] == expected


MESSAGES = "/ai-gateway/anthropic/v1/messages"
RESPONSES = "/ai-gateway/codex/v1/responses"
GEMINI = "/ai-gateway/gemini/v1beta/models/system.ai.{model}:generateContent"
OPEN_RESPONSES = "/ai-gateway/mlflow/v1/responses"
CHAT_COMPLETIONS = "/ai-gateway/mlflow/v1/chat/completions"
DIRECT_MODELS = ("gpt-6-1-sol", "claude-haiku-5-5", "gemini-9-flash", "glm-9")
DIRECT_PATHS = {
    "claude": (MESSAGES,) * 4,
    "codex": (RESPONSES,) * 4,
    "antigravity": (CHAT_COMPLETIONS, CHAT_COMPLETIONS, GEMINI, CHAT_COMPLETIONS),
    "copilot": (OPEN_RESPONSES, MESSAGES, CHAT_COMPLETIONS, CHAT_COMPLETIONS),
    "pi": (RESPONSES, MESSAGES, GEMINI, RESPONSES),
    "opencode": (RESPONSES, MESSAGES, GEMINI, OPEN_RESPONSES),
    "kilo": (RESPONSES, MESSAGES, GEMINI, OPEN_RESPONSES),
}


@pytest.mark.parametrize(
    ("harness", "model", "expected"),
    [
        (harness, model, path)
        for harness in run.HARNESSES
        for model, path in zip(DIRECT_MODELS, DIRECT_PATHS[harness], strict=True)
    ],
)
def test_direct_call_sends_the_model_and_question_on_the_harness_route(harness, model, expected):
    sent = []
    gateway = run.Gateway.__new__(run.Gateway)
    gateway.request = lambda path, body: sent.append((path, body)) or (200, "{}")

    assert run.Runner(harness, gateway, ROOT, PUBLIC, {}).direct_call(model)[0] == "accepted"
    [(path, body)] = sent
    text = path + json.dumps(body)
    assert path == expected.replace("{model}", model) and body["tools"]
    if expected != GEMINI:
        assert body["model"] == f"system.ai.{model}"
    assert run.QUESTION in text and "{prompt}" not in text and "{model}" not in text


@pytest.mark.parametrize(
    ("harness", "model", "route"),
    [
        ("antigravity", "gemini-4-neon", "gemini"),
        ("antigravity", "claude-haiku-5-5", "completions"),
        ("copilot", "claude-haiku-5-5", "anthropic"),
        ("copilot", "gpt-6-1-sol", "responses"),
        ("copilot", "glm-5-4", "completions"),
        ("pi", "claude-haiku-5-5", "databricks-claude"),
        ("pi", "gemini-4-neon", "databricks-gemini"),
        ("pi", "gpt-6-1-sol", "databricks-openai"),
        ("pi", "glm-5-4", "databricks-openai"),
        *(
            (harness, model, route)
            for harness in ("opencode", "kilo")
            for model, route in (
                ("claude-haiku-5-5", "databricks-anthropic"),
                ("gemini-4-neon", "databricks-google"),
                ("gpt-6-1-sol", "databricks-openai"),
                ("glm-5-4", "databricks-oss"),
                ("grok-4-7", "databricks-grok"),
            )
        ),
    ],
)
def test_agents_with_several_apis_use_ugs_own_rule(harness, model, route):
    gateway = run.Gateway.__new__(run.Gateway)
    runner = run.Runner(harness, gateway, ROOT, PUBLIC, {})

    assert runner.direct_route(model) == route
    assert route in SPECS[harness]["direct"]


def test_codex_gets_the_name_its_catalog_uses():
    gateway = run.Gateway.__new__(run.Gateway)
    runner = run.Runner("codex", gateway, ROOT, PUBLIC, {})

    assert runner.model_argument("gpt-6-1-sol") == "gpt-6.1-sol"
    assert runner.model_argument("glm-5-4") == "system.ai.glm-5-4"


@pytest.mark.parametrize("harness", run.HARNESSES)
def test_harness_workflow_is_manual_and_names_its_run(harness):
    workflow = (ROOT / f".github/workflows/{harness}-model-compatibility.yml").read_text()
    trigger = workflow.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]

    assert "workflow_dispatch:" in trigger
    for event in ("push", "pull_request", "issue_comment", "workflow_run", "schedule"):
        assert not re.search(rf"(?m)^  {event}", trigger)
    assert "inputs.request_id" in workflow.split("\non:\n", 1)[0]
    assert "uses: ./.github/workflows/model-compatibility.yml" in workflow
    assert f"harness: {harness}\n" in workflow


def installed_package(tmp_path, package, version):
    """Run the shared job's install step with stub commands: (exit code, what npm was asked for)."""
    workflow = (ROOT / ".github/workflows/model-compatibility.yml").read_text()
    step = workflow.split("      - name: Install ug and the agent\n", 1)[1]
    script = step.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0]
    script = textwrap.dedent(script)
    for name, body in {"uv": "", "kilo": "", "npm": 'echo "$3" > "$NPM_LOG"'}.items():
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    log = tmp_path / "npm.log"
    env = {
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "GITHUB_PATH": str(tmp_path / "path"),
        "NPM_LOG": str(log),
        "HARNESS": "kilo",
        "AGENT_PACKAGE": package,
        "AGENT_VERSION": version,
    }
    code = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True).returncode
    return code, log.read_text().strip() if log.exists() else None


@pytest.mark.skipif(sys.platform == "win32", reason="the job runs on Linux")
@pytest.mark.parametrize(
    ("package", "version", "expected"),
    [
        ("@kilocode/cli@7", "", "@kilocode/cli@7"),
        ("@kilocode/cli@7", "7.10.0", "@kilocode/cli@7.10.0"),
        ("opencode-ai@1", "1.19.5", "opencode-ai@1.19.5"),
    ],
)
def test_a_run_can_ask_for_an_exact_agent_version(tmp_path, package, version, expected):
    assert installed_package(tmp_path, package, version) == (0, expected)


@pytest.mark.skipif(sys.platform == "win32", reason="the job runs on Linux")
@pytest.mark.parametrize(
    "version", ["latest", "npm:other@1.0.0", "1.2.3; true", "https://a.example/x"]
)
def test_anything_but_an_exact_version_installs_nothing(tmp_path, version):
    assert installed_package(tmp_path, "@kilocode/cli@7", version) == (1, None)


@pytest.mark.parametrize("harness", sorted(set(run.HARNESSES) - {"antigravity"}))
def test_npm_agents_pass_the_requested_version_on(harness):
    workflow = (ROOT / f".github/workflows/{harness}-model-compatibility.yml").read_text()

    trigger = workflow.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]

    assert re.search(r"(?m)^      version:\n(        .+\n)*?        default: ''$", trigger)
    assert "      version: ${{ inputs.version }}\n" in workflow


@posix_only
def test_a_prod_run_is_unchanged(launch, tmp_path):
    code, [row], _, _ = launch("works")

    assert code == 0
    assert "target" not in row and "ug_headers" not in row
    assert "target" not in json.loads((tmp_path / "out/claude-summary.json").read_text())


@posix_only
def test_a_staging_run_says_so(launch, tmp_path):
    code, [row], public, binaries = launch("works", target="staging")

    assert code == 0
    assert row["target"] == "staging" and "ug_headers" not in row
    summary = json.loads((tmp_path / "out/claude-staging-summary.json").read_text())
    assert summary["target"] == "staging"
    env = json.loads((binaries / "env.json").read_text())
    assert "UG_HEADERS" not in env
    assert "my-staging-workspace" not in public


@posix_only
def test_a_staging_run_without_its_secrets_stops_instead_of_testing_prod(launch):
    code, rows, public, _ = launch("works", target="staging", staging_secrets=False)

    assert code == 3 and rows == []
    assert "Set the `staging` environment's STAGING_TEST_WORKSPACE, STAGING_CLIENT_ID" in public


@posix_only
def test_the_deferred_tool_check_runs_only_when_asked(launch):
    code, [row], public, binaries = launch("works")

    assert code == 0 and row["status"] == "PASS"
    assert run.DEFERRED_TOOL not in row["checks"] and run.DEFERRED_TOOL not in row["tries"]
    assert "Deferred tool" not in public


@posix_only
def test_a_deferred_tool_found_through_tool_search_and_used_passes(launch):
    code, [row], public, binaries = launch("works", deferred_tool=True)

    assert code == 0
    assert row["status"] == "PASS"
    assert row["checks"][run.DEFERRED_TOOL] == "PASS"
    [attempt] = row["tries"][run.DEFERRED_TOOL]
    assert attempt["outcome"] == "pass" and attempt["tool_search"] is True
    assert "| Deferred tool |" in public
    summary_file = json.loads((binaries.parent / "out/claude-summary.json").read_text())
    assert summary_file[run.DEFERRED_TOOL] is True


@posix_only
def test_a_notebook_left_unedited_fails_the_deferred_tool_check(launch):
    code, [row], public, binaries = launch("noedit", deferred_tool=True)

    assert code == 0
    assert row["checks"]["tool_call"] == "PASS"
    assert row["checks"][run.DEFERRED_TOOL] == "FAIL"
    assert row["status"] == "PARTIAL"
    assert [one["tool_search"] for one in row["tries"][run.DEFERRED_TOOL]] == [False] * 3
    assert "deferred_tool: 3 tries, wrong result" in row["reason"]


@posix_only
def test_a_harness_without_the_deferred_tool_check_refuses_it(launch):
    code, rows, public, binaries = launch(
        "works", "gpt-6-1-sol", harness="codex", deferred_tool=True
    )

    assert code == 3 and rows == []
    assert "ug codex has no deferred_tool check" in public
    assert not (binaries / "env.json").exists()


@posix_only
def test_a_blocked_prompt_run_refuses_the_deferred_tool_check(launch):
    code, rows, public, binaries = launch(
        "works", "gemini-3-pro", harness="claude", blocked_prompt=True, deferred_tool=True
    )

    assert code == 3 and rows == []
    assert "drop deferred_tool" in public
    assert not (binaries / "env.json").exists()


@pytest.mark.parametrize(
    ("source", "edited"),
    [
        (['print("deferred-ok")'], True),
        ('print("deferred-ok")\n', True),
        (['print("old")'], False),
        ([None], False),
        (None, False),
        ("inserted", False),
        ("renamed", False),
    ],
)
def test_the_notebook_judge_reads_the_first_cell(tmp_path, source, edited):
    notebook = json.loads(run.NOTEBOOK)
    if source is None:
        notebook["cells"] = []
    elif source == "inserted":
        added = {**notebook["cells"][0], "id": "c0", "source": ['print("deferred-ok")']}
        notebook["cells"].insert(0, added)
    elif source == "renamed":
        notebook["cells"][0].update(id="c2", source=['print("deferred-ok")'])
    else:
        notebook["cells"][0]["source"] = source
    (tmp_path / "notebook.ipynb").write_text(json.dumps(notebook))

    assert run.notebook_edited(tmp_path) is edited


def test_a_missing_or_broken_notebook_is_not_edited(tmp_path):
    assert not run.notebook_edited(tmp_path)
    (tmp_path / "notebook.ipynb").write_text("{")
    assert not run.notebook_edited(tmp_path)


def test_tool_search_shows_only_in_a_tool_use_block(tmp_path):
    projects = tmp_path / ".claude/projects/p"
    projects.mkdir(parents=True)
    text = {"type": "assistant", "message": {"content": [{"type": "text", "text": "ToolSearch"}]}}
    (projects / "s.jsonl").write_text(json.dumps(text) + "\nnot json\n")
    assert not run.used_tool_search(tmp_path)

    named = {"type": "text", "name": "ToolSearch", "text": "x"}
    (projects / "u.jsonl").write_text(json.dumps({"message": {"content": [named]}}))
    assert not run.used_tool_search(tmp_path)

    search = {"type": "tool_use", "name": "ToolSearch", "input": {}}
    (projects / "t.jsonl").write_text(json.dumps({"message": {"content": [search]}}))
    assert run.used_tool_search(tmp_path)


@posix_only
def test_headers_go_only_to_a_harness_that_sends_them_on_model_requests(
    launch, monkeypatch, tmp_path
):
    # Every harness sends them today, so drop the flag from a copy of one harness's spec.
    specs = tmp_path / "harnesses"
    shutil.copytree(run.SPECS, specs)
    spec = json.loads((specs / "claude.json").read_text(encoding="utf-8"))
    del spec["forwards_ug_headers"]
    (specs / "claude.json").write_text(json.dumps(spec), encoding="utf-8")
    monkeypatch.setattr(run, "SPECS", specs)

    code, rows, public, binaries = launch("works", target="staging", ug_headers=SWAP_HEADER)

    assert code == 3 and rows == []
    assert "ug claude doesn't send UG_HEADERS on its model requests" in public
    assert not (binaries / "env.json").exists()


@posix_only
def test_headers_are_refused_for_a_pi_that_would_drop_them(launch):
    # ug only warns about a Pi too old to send them, so its requests would go to regular staging.
    code, rows, public, binaries = launch(
        "works", harness="pi", target="staging", ug_headers=SWAP_HEADER, version="0.80.3"
    )

    assert code == 3 and rows == []
    assert "ug pi sends UG_HEADERS only with pi 0.80.4 or later, and this run installed 0.80.3" in (
        " ".join(public.split())
    )
    assert not (binaries / "env.json").exists()


@pytest.mark.parametrize(
    ("version", "refused"),
    [("0.80.3", True), ("0.9.9", True), ("0.80.4", False), ("1.12.0", False)],
)
def test_ug_headers_need_the_agent_version_that_sends_them(monkeypatch, version, refused):
    monkeypatch.setattr(run, "installed_version", lambda harness: version)

    assert bool(run.ug_headers_version_error("pi")) is refused


def test_an_agent_ug_always_sends_them_for_has_no_version_floor(monkeypatch):
    monkeypatch.setattr(run, "installed_version", lambda harness: pytest.fail("version read"))

    assert run.ug_headers_version_error("codex") == ""


@posix_only
def test_headers_are_refused_on_a_prod_run(launch):
    # A routing header meant for a test deployment would otherwise go to prod with prod's login.
    code, rows, public, binaries = launch(
        "works", "gpt-6-1-sol", harness="codex", ug_headers=SWAP_HEADER
    )

    assert code == 3 and rows == []
    assert "ug_headers is only for staging runs" in public
    assert not (binaries / "env.json").exists()


def test_ug_headers_inputs_warn_against_credentials():
    for workflow in sorted((ROOT / ".github/workflows").glob("*-model-compatibility.yml")):
        text = workflow.read_text(encoding="utf-8")
        if "ug_headers:" in text:
            assert "Staging only, and public:" in text and "never a credential" in text, (
                workflow.name
            )


def test_only_harnesses_whose_agent_reads_ug_headers_take_them():
    # A flagged harness that drops the headers sends a swap run to regular staging, which then
    # passes as if the swap had been tested.
    agents = ROOT / "src/ucode/agents"
    for spec in sorted((run.HERE / "harnesses").glob("*.json")):
        if not json.loads(spec.read_text(encoding="utf-8")).get("forwards_ug_headers"):
            continue
        source = (agents / f"{spec.stem}.py").read_text(encoding="utf-8")
        siblings = re.findall(r"^from \. import (\w+)", source, re.MULTILINE)
        sources = [source] + [
            (agents / f"{name}.py").read_text(encoding="utf-8") for name in siblings
        ]
        assert any("ug_headers" in text for text in sources), spec.stem


@posix_only
@pytest.mark.parametrize(
    ("harness", "model"), [("claude", "claude-haiku-5-5"), ("codex", "gpt-6-1-sol")]
)
def test_a_harness_that_sends_headers_gets_them_masked(launch, tmp_path, harness, model):
    code, [row], public, binaries = launch(
        "works", model, harness=harness, target="staging", ug_headers=SWAP_HEADER
    )

    assert code == 0
    assert row["status"] == "PASS"
    assert row["target"] == "staging" and row["ug_headers"] is True
    env = json.loads((binaries / "env.json").read_text())
    assert env["UG_HEADERS"] == SWAP_HEADER
    # Only the mask command names the value; Actions hides it everywhere after that.
    value = SWAP_HEADER.partition(": ")[2]
    assert public.count(value) == 1 and f"::add-mask::{value}\n" in public
    assert "UG_HEADERS" not in os.environ


def test_ug_headers_input_needs_a_valid_header():
    with pytest.raises(run.SetupError, match="1 line\\(s\\) that aren't a valid"):
        run.requested_headers("not a header")
    assert run.requested_headers("") == {}


def test_ug_headers_input_refuses_any_bad_line(capsys):
    # ug would skip the bad line, so the run would go to the wrong target and still pass.
    with pytest.raises(run.SetupError, match="1 line\\(s\\)") as error:
        run.requested_headers("x-databricks-traffic-id: my-swap\nx-other my-value")
    assert "my-swap" not in str(error.value) and "my-value" not in str(error.value)
    assert "::add-mask::" not in capsys.readouterr().out
    assert run.requested_headers("x-a: 12345678\n\nx-b: abcdefgh") == {
        "x-a": "12345678",
        "x-b": "abcdefgh",
    }


def test_ug_headers_values_too_short_to_hide_safely_are_refused(capsys):
    # Hiding `1` everywhere would turn every 1 in the results into `<header>`.
    with pytest.raises(run.SetupError, match="at least 8 characters"):
        run.requested_headers("x-debug: 1")
    # Actions can't take a mask back, so a refused value must never be masked.
    assert "::add-mask::" not in capsys.readouterr().out


def test_gateway_requests_carry_the_headers(monkeypatch, tmp_path):
    sent = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    def urlopen(request, timeout):
        sent.update({name.lower(): value for name, value in request.header_items()})
        return Response()

    monkeypatch.setattr(run.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(run.Gateway, "mint", lambda self: TOKEN)
    headers = {"x-databricks-traffic-id": "testenv://liteswap/my-swap"}
    gateway = run.Gateway(STAGING_ENVIRON, tmp_path / "token", "staging", headers)

    assert gateway.request("/x") == (200, "{}")
    assert sent["x-databricks-traffic-id"] == "testenv://liteswap/my-swap"

    # A requested header never replaces the login or the body's content type.
    gateway.headers = {"Authorization": "Bearer other", "content-type": "text/plain"}
    gateway.request("/x")
    assert sent["authorization"] == f"Bearer {TOKEN}"
    assert sent["content-type"] == "application/json"
    assert gateway.workspace == STAGING_WORKSPACE
    assert run.hide_headers("routed to testenv://liteswap/my-swap", headers) == (
        "routed to <header>"
    )


STAGING_ENVIRON = {
    "STAGING_TEST_WORKSPACE": STAGING_WORKSPACE,
    "DATABRICKS_CLIENT_ID": CLIENT_ID,
    "DATABRICKS_CLIENT_SECRET": CLIENT_SECRET,
}


class TokenEndpoint:
    """The workspace's OAuth token endpoint: hands out numbered tokens, or fails with ``status``."""

    def __init__(self, monkeypatch, status: int = 200):
        self.requests: list[urllib.request.Request] = []
        self.status = status
        monkeypatch.setattr(run.urllib.request, "urlopen", self.urlopen)

    def urlopen(self, request, timeout):
        self.requests.append(request)
        if self.status != 200:
            raise urllib.error.HTTPError(request.full_url, self.status, "no", {}, io.BytesIO(b""))
        return io.BytesIO(json.dumps({"access_token": f"minted-{len(self.requests)}"}).encode())


def test_a_staging_gateway_logs_in_with_client_credentials(monkeypatch, tmp_path, capsys):
    endpoint = TokenEndpoint(monkeypatch)

    gateway = run.Gateway(STAGING_ENVIRON, tmp_path / "token", "staging")

    [request] = endpoint.requests
    assert request.full_url == f"{STAGING_WORKSPACE}/oidc/v1/token"
    assert (
        request.get_header("Authorization")
        == "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    )
    assert urllib.parse.parse_qs(request.data.decode()) == {
        "grant_type": ["client_credentials"],
        "scope": ["all-apis"],
    }
    assert gateway.token == "minted-1"
    assert (tmp_path / "token").read_text() == "minted-1"
    # Only the mask command names the token; Actions hides it everywhere after that.
    assert capsys.readouterr().out == "::add-mask::minted-1\n"


def test_a_staging_token_is_replaced_before_it_expires(monkeypatch, tmp_path):
    endpoint = TokenEndpoint(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(run.time, "monotonic", lambda: now[0])
    gateway = run.Gateway(STAGING_ENVIRON, tmp_path / "token", "staging")

    now[0] += run.TOKEN_REFRESH_SECONDS - 1
    gateway.refresh()
    assert gateway.token == "minted-1" and len(endpoint.requests) == 1

    now[0] += 1
    replaced, os_replace = [], os.replace
    monkeypatch.setattr(
        run.os, "replace", lambda *paths: replaced.append(paths) or os_replace(*paths)
    )
    gateway.refresh()
    assert gateway.token == "minted-2"
    # Agents read the file at any time, so it's swapped in whole rather than rewritten in place.
    assert replaced == [(tmp_path / "token.new", tmp_path / "token")]
    assert (tmp_path / "token").read_text() == "minted-2"
    if os.name != "nt":  # Windows reports 0o666 whatever the mode; the job runs on Linux.
        assert (tmp_path / "token").stat().st_mode & 0o777 == 0o600
    runner = run.Runner.__new__(run.Runner)
    runner.gateway, runner.external, runner.public, runner.private = gateway, False, set(), set()
    assert "minted-1" not in runner.clean("old minted-1 new minted-2")

    # A failed refresh keeps the token, which is still valid for a while.
    endpoint.status = 503
    now[0] += run.TOKEN_REFRESH_SECONDS
    gateway.refresh()
    assert gateway.token == "minted-2"


def test_every_launch_checks_the_token_first(monkeypatch, tmp_path):
    # A case's retries can run longer than the refresh margin, so a token checked only when the
    # case starts can expire before its last try.
    events = []
    stub_launches(monkeypatch, (1, "", "boom"))
    launch = run.run_command
    monkeypatch.setattr(
        run, "run_command", lambda argv, *rest: events.append(argv[1]) or launch(argv, *rest)
    )
    monkeypatch.setattr(run.Gateway, "refresh", lambda self: events.append("refresh"))
    monkeypatch.setattr(run.Gateway, "request", lambda self, path, body=None: (200, "{}"))

    stub_runner(tmp_path, "codex").case("gpt-6-1-sol")

    # Each try sets up its own home with `ug <harness> configure` before it launches.
    events = [event for event in events if event != "configure"]
    launches = [i for i, event in enumerate(events) if event != "refresh"]
    assert len(launches) > 1
    assert all(events[i - 1] == "refresh" for i in launches)


def test_a_token_reply_that_isnt_an_object_is_a_login_error(monkeypatch, tmp_path):
    # A refresh keeps the current token only on a login error; anything else would end the case.
    monkeypatch.setattr(run.urllib.request, "urlopen", lambda request, timeout: io.BytesIO(b"[]"))

    with pytest.raises(run.SetupError, match="no access token"):
        run.Gateway(STAGING_ENVIRON, tmp_path / "token", "staging")


@pytest.mark.parametrize("error", [http.client.IncompleteRead(b"{"), http.client.BadStatusLine("")])
def test_a_broken_token_reply_is_a_login_error(monkeypatch, tmp_path, error):
    # A refresh keeps the current token only on a login error; anything else would end the run.
    def urlopen(request, timeout):
        raise error

    monkeypatch.setattr(run.urllib.request, "urlopen", urlopen)

    with pytest.raises(run.SetupError, match="login error"):
        run.Gateway(STAGING_ENVIRON, tmp_path / "token", "staging")


def test_a_missing_staging_secret_is_named_without_its_value(tmp_path):
    # Telling which secret didn't arrive separates an unset secret from one the workflow dropped.
    environ = {**STAGING_ENVIRON, "DATABRICKS_CLIENT_SECRET": ""}

    with pytest.raises(run.SetupError) as error:
        run.Gateway(environ, tmp_path / "token", "staging")

    message = str(error.value)
    assert (
        "Set: STAGING_TEST_WORKSPACE=true, STAGING_CLIENT_ID=true, STAGING_CLIENT_SECRET=false."
        in message
    )
    assert STAGING_WORKSPACE not in message and CLIENT_ID not in message


def test_a_refused_staging_login_stops_without_naming_the_credentials(monkeypatch, tmp_path):
    TokenEndpoint(monkeypatch, status=401)

    with pytest.raises(run.SetupError, match="login error") as error:
        run.Gateway(STAGING_ENVIRON, tmp_path / "token", "staging")

    assert CLIENT_ID not in str(error.value) and CLIENT_SECRET not in str(error.value)


def test_a_prod_gateway_ignores_client_credentials(monkeypatch, tmp_path):
    endpoint = TokenEndpoint(monkeypatch)
    environ = {**STAGING_ENVIRON, "UCODE_TEST_WORKSPACE": WORKSPACE, "DATABRICKS_BEARER": TOKEN}

    gateway = run.Gateway(environ, tmp_path / "token")
    gateway.refresh()

    assert endpoint.requests == [] and gateway.token == TOKEN


LOGIN_ENVIRON = dict(zip(run.login_secrets("UG_ANTHROPIC_MPS"), LOGIN_VALUES, strict=True))


@pytest.mark.parametrize("target", ["prod", "staging"])
def test_a_login_gateway_mints_from_its_own_client_credentials(monkeypatch, tmp_path, target):
    endpoint = TokenEndpoint(monkeypatch)
    environ = {
        **STAGING_ENVIRON,
        "UCODE_TEST_WORKSPACE": WORKSPACE,
        "DATABRICKS_BEARER": TOKEN,
        **LOGIN_ENVIRON,
    }
    headers = {"x-databricks-traffic-id": "testenv://liteswap/my-swap"}

    gateway = run.Gateway(environ, tmp_path / "token", target, headers, login="UG_ANTHROPIC_MPS")

    [request] = endpoint.requests
    assert request.full_url == f"{LOGIN_URL}/oidc/v1/token"
    assert (
        request.get_header("Authorization")
        == "Basic " + base64.b64encode(b"my-login-client-id:my-login-client-secret").decode()
    )
    assert gateway.workspace == LOGIN_URL and gateway.token == "minted-1"
    assert gateway.headers == headers
    assert (tmp_path / "token").read_text() == "minted-1"


@pytest.mark.parametrize("missing", run.login_secrets("UG_ANTHROPIC_MPS"))
def test_a_missing_login_secret_is_named_without_its_value(tmp_path, missing):
    environ = {**LOGIN_ENVIRON, missing: ""}

    with pytest.raises(run.SetupError) as error:
        run.Gateway(environ, tmp_path / "token", login="UG_ANTHROPIC_MPS")

    message = str(error.value)
    assert f"{missing}=false" in message
    for name in run.login_secrets("UG_ANTHROPIC_MPS"):
        if name != missing:
            assert f"{name}=true" in message
    assert not any(value in message for value in LOGIN_VALUES)


def test_workflows_give_each_target_only_its_own_secrets():
    workflow = (ROOT / ".github/workflows/model-compatibility.yml").read_text()

    # An anthropic run logs in only with its service's own login, so it gets neither target's.
    ordinary = "inputs.provider != 'anthropic' && inputs.target"
    for secret in ("UCODE_TEST_WORKSPACE", "DATABRICKS_BEARER"):
        assert f"{secret}: ${{{{ {ordinary} != 'staging' && secrets.{secret} || '' }}}}" in workflow
    for name, source in (
        ("STAGING_TEST_WORKSPACE", "secrets.STAGING_TEST_WORKSPACE"),
        ("DATABRICKS_CLIENT_ID", "secrets.STAGING_CLIENT_ID"),
        ("DATABRICKS_CLIENT_SECRET", "secrets.STAGING_CLIENT_SECRET"),
    ):
        assert f"{name}: ${{{{ {ordinary} == 'staging' && {source} || '' }}}}" in workflow
    step = workflow.split("      - name: Test the models\n", 1)[1].split("        run: |\n", 1)[0]
    for line in step.splitlines():
        if "secrets." in line:
            login = line.strip().startswith("UG_ANTHROPIC_MPS_")
            assert ("inputs.provider == 'anthropic'" in line) == login, line
            assert ("inputs.provider != 'anthropic'" in line) != login, line
    # Actions prints variables in the logs, which anyone can read, so the workspace and client id
    # are secrets too.
    assert "vars." not in workflow
    # The environment admits only protected branches, so a pull request can't read its secret.
    assert "    environment: ${{ inputs.target == 'staging' && 'staging' || '' }}\n" in workflow
    assert '--target "$TARGET"' in workflow
    for harness in run.HARNESSES:
        caller = (ROOT / f".github/workflows/{harness}-model-compatibility.yml").read_text()
        trigger = caller.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
        assert "      target:\n" in trigger, harness
        # A harness that can't send the headers doesn't offer them, so no run can ask it to.
        offers_headers = "      ug_headers:\n" in trigger
        assert offers_headers == bool(SPECS[harness].get("forwards_ug_headers")), harness
        # Only a harness with the check offers it.
        offers_deferred_tool = "      deferred_tool:\n" in trigger
        assert offers_deferred_tool == (run.DEFERRED_TOOL in SPECS[harness]), harness
        assert "      target: ${{ inputs.target }}\n" in caller, harness
        # A called job gets an environment secret only when its caller passes it by name.
        passed = caller.split("\njobs:\n", 1)[1]
        for secret in run.STAGING_SECRETS:
            assert f"      {secret}: ${{{{ secrets.{secret} }}}}\n" in passed, harness
            assert f"      {secret}:\n        required: false\n" in workflow


def test_runs_of_one_harness_queue_without_cancelling_each_other():
    workflow = (ROOT / ".github/workflows/model-compatibility.yml").read_text()

    # Staging and the Anthropic service's workspace have their own rate limits, so their runs
    # needn't wait behind the daily prod round.
    assert (
        "group: model-compatibility-${{ inputs.harness }}-"
        "${{ inputs.provider == 'anthropic' && 'anthropic-mps' || inputs.target || 'prod' }}\n"
        "      queue: max\n"
    ) in workflow
    assert "cancel-in-progress: true" not in workflow


def test_workflows_never_print_the_requested_models():
    # Actions prints scripts, step environments and reusable-workflow inputs.
    for path in (ROOT / ".github/workflows").glob("*model-compatibility.yml"):
        assert "inputs.models" not in path.read_text(), path.name
        assert "inputs.ug_headers" not in path.read_text(), path.name


def test_shared_job_installs_only_from_the_lockfile_and_internal_proxies():
    workflow = (ROOT / ".github/workflows/model-compatibility.yml").read_text()

    assert "group: databricks-protected-runner-group" in workflow
    assert "UV_INDEX_URL: https://pypi-proxy.cloud.databricks.com/simple" in workflow
    assert "NPM_CONFIG_REGISTRY: https://npm-proxy.cloud.databricks.com" in workflow
    assert "uv sync --locked" in workflow
    assert "uv lock" not in workflow and "uv tool install" not in workflow


def test_shared_job_uploads_results_even_after_a_failure():
    workflow = (ROOT / ".github/workflows/model-compatibility.yml").read_text()
    upload = workflow.split("      - name: Upload the results\n", 1)[1]

    assert "if: ${{ !cancelled() }}" in upload
    assert (
        "name: ${{ inputs.harness }}-${{ inputs.provider == 'location' && 'location-' || "
        "inputs.provider != 'databricks' && 'external-' || '' }}"
        "${{ inputs.target == 'staging' && 'staging-' || '' }}model-compatibility\n"
    ) in upload
    assert set(re.findall(r"secrets\.(\w+)", workflow)) == {
        "UCODE_TEST_WORKSPACE",
        "DATABRICKS_BEARER",
        "STAGING_TEST_WORKSPACE",
        "STAGING_CLIENT_ID",
        "STAGING_CLIENT_SECRET",
        "UG_ANTHROPIC_MPS_CLIENT_SECRET",
    }


def test_anthropic_mps_login_reaches_only_the_anthropic_provider():
    shared = (ROOT / ".github/workflows/model-compatibility.yml").read_text(encoding="utf-8")
    secret = "UG_ANTHROPIC_MPS_CLIENT_SECRET"
    assert f"      {secret}:\n        required: false\n" in shared
    assert (
        f"          {secret}: ${{{{ inputs.provider == 'anthropic' && secrets.{secret} || '' }}}}\n"
        in shared
    )
    # The workspace and client id are integration's `anthropic-mps` constants, not secrets.
    integration = (ROOT / ".github/workflows/integration.yml").read_text(encoding="utf-8")
    lane = integration.split("\n  anthropic-mps:\n", 1)[1].split("\n    steps:\n", 1)[0]
    workspace = re.search(r"UCODE_TEST_WORKSPACE: (\S+)", lane)[1]
    client_id = re.search(r"DATABRICKS_CLIENT_ID: (\S+)", lane)[1]
    for name, value in (("WORKSPACE", workspace), ("CLIENT_ID", client_id)):
        assert (
            f"          UG_ANTHROPIC_MPS_{name}: "
            f"${{{{ inputs.provider == 'anthropic' && '{value}' || '' }}}}\n"
        ) in shared, name

    callers = [
        path
        for path in sorted((ROOT / ".github/workflows").glob("*-model-compatibility.yml"))
        if "uses: ./.github/workflows/model-compatibility.yml" in path.read_text(encoding="utf-8")
    ]
    assert len(callers) == len(run.PROVIDER_HARNESSES)
    for path in callers:
        assert f"      {secret}: ${{{{ secrets.{secret} }}}}\n" in path.read_text(encoding="utf-8")


# Made-up entries, so that changing providers.json never breaks these tests.
LUNA = run.External("openai", "main.ucode.test_openai", "gpt-6-luna", "responses")
GLM = run.External("bedrock_runtime", "main.ucode.test_runtime", "zai.glm-5", "chat_completions")
GLM_MANTLE = run.External("bedrock_mantle", "main.ucode.test_mantle", GLM.model, GLM.api)
FLASH = run.External(
    "gemini_enterprise", "main.ucode.test_gemini", "gemini-3.8-flash", "generate_content"
)
HAIKU = run.External(
    "anthropic",
    "main.ucode.test_anthropic",
    "claude-haiku-5-5",
    "messages",
    login="UG_ANTHROPIC_MPS",
)
OTHER = run.External("azure_openai", "main.ucode.test_azure", "gpt-4.1", "chat_completions")
SERVICE = f"Model provider service '{LUNA.service}'"


@pytest.fixture
def listed(monkeypatch):
    models = [LUNA, GLM, GLM_MANTLE, FLASH, HAIKU]
    monkeypatch.setattr(run, "EXTERNAL_MODELS", models)
    # `--provider` offers only providers.json's providers, which these made-up ones needn't match.
    monkeypatch.setattr(run, "PROVIDERS", tuple(dict.fromkeys(one.provider for one in models)))


ANSWERED = {
    "messages": json.dumps({"content": [{"type": "text", "text": "4"}]}),
    "responses": json.dumps(
        {"output": [{"type": "message", "content": [{"type": "output_text", "text": "4"}]}]}
    ),
    "chat_completions": json.dumps({"choices": [{"message": {"content": "4"}}]}),
    "generate_content": json.dumps({"candidates": [{"content": {"parts": [{"text": "4"}]}}]}),
}


def external_result(monkeypatch, tmp_path, harness, external, result, reply, minutes=200):
    """One external row, its launches, and the direct requests; ``reply`` answers by path."""
    launches, requests = stub_launches(monkeypatch, result), []

    def request(self, path, body=None, headers=None):
        if not body:
            return 200, "{}"
        requests.append((path, body, headers))
        return reply(path)

    monkeypatch.setattr(run.Gateway, "request", request)
    runner = stub_runner(tmp_path, harness, minutes=minutes, external=True)
    return runner.case(external.model, external), launches, requests


def answer_by_path(path):
    api = next(api for api, (ending, _) in run.APIS.items() if path.endswith(ending))
    return 200, ANSWERED[api]


def test_an_external_model_is_launched_through_its_provider(listed, monkeypatch, tmp_path):
    row, launches, requests = external_result(
        monkeypatch, tmp_path, "codex", LUNA, (1, "", "it broke"), answer_by_path
    )

    assert launches[0][:4] == ["ug", "codex", "--provider", LUNA.service]
    assert "gpt-6-luna" in launches[0] and "system.ai" not in " ".join(launches[0])
    assert row["provider"] == "openai" and row["provider_service"] == LUNA.service
    assert row["model"] == "gpt-6-luna" and row["api"] == "responses"
    assert row["command"] == f"ug codex --provider {LUNA.service} --model gpt-6-luna"
    assert row["direct_checks"] == [
        {"api": "responses", "ok": True, "http_status": 200, "error": ""}
    ]
    assert row["status"] == "FAIL"
    path, body, headers = requests[0]
    assert body["model"] == "gpt-6-luna"
    assert headers["Databricks-Model-Provider-Service"] == LUNA.service
    tags = json.loads(headers["Databricks-Ai-Gateway-Request-Tags"])
    assert tags["ug_factory_case"] == row["case_id"]


@pytest.mark.parametrize("external", [GLM, HAIKU])
def test_a_listed_harness_calls_each_model_on_its_listed_api(
    listed, monkeypatch, tmp_path, external
):
    row, launches, requests = external_result(
        monkeypatch, tmp_path, "pi", external, (1, "", "it broke"), answer_by_path
    )

    assert launches[0][:4] == ["ug", "pi", "--provider", external.service]
    assert row["api"] == external.api
    assert [check["api"] for check in row["direct_checks"]] == [external.api]
    path, body, headers = requests[0]
    assert path.endswith(run.APIS[external.api][0]) and body["model"] == external.model
    assert headers["Databricks-Model-Provider-Service"] == external.service


# Claude Code can't route to a Gemini Enterprise service, so the gateway's refusal of Messages
# doesn't skip the launch, and ug's own refusal is the one shown.
FLASH_SERVICE = f"Model provider service '{FLASH.service}'"


@pytest.mark.parametrize(
    ("harness", "external", "refusal"),
    [
        (
            "claude",
            FLASH,
            f"{FLASH_SERVICE} is a 'gemini_enterprise' provider,\nwhich claude can't route to"
            " (supported: x).",
        ),
        ("claude", FLASH, f"{FLASH_SERVICE} exposes no compatible\nmodels for claude."),
        ("claude", FLASH, f"{FLASH_SERVICE} has no models Claude Code\ncan use."),
        ("copilot", LUNA, SPECS["copilot"]["not_offered"].replace("{model}", LUNA.model)),
    ],
)
def test_ugs_refusal_of_a_provider_is_quoted_and_not_retried(
    listed, monkeypatch, tmp_path, harness, external, refusal
):
    def reply(path):
        # A refused API alone would skip the harness; ug's own refusal must still be shown.
        return (400, "no") if path.endswith("/messages") else answer_by_path(path)

    row, launches, _ = external_result(
        monkeypatch, tmp_path, harness, external, (1, "", f"ERROR {refusal}"), reply
    )

    assert row["status"] == "NOT SUPPORTED" and row["suspected_layer"] == "ug"
    assert row["api"] is None and len(launches) == 1
    assert {check["api"] for check in row["direct_checks"]} >= {external.api}
    assert row["error_excerpt"] == " ".join(refusal.split())


@pytest.mark.parametrize(
    ("external", "path"),
    [
        (HAIKU, "/ai-gateway/anthropic/v1/messages"),
        (LUNA, "/ai-gateway/openai/v1/responses"),
        (OTHER, "/ai-gateway/openai/v1/chat/completions"),
    ],
    ids=["messages", "responses", "chat completions"],
)
def test_copilot_uses_the_api_that_ug_picks(listed, monkeypatch, tmp_path, external, path):
    row, _, requests = external_result(
        monkeypatch, tmp_path, "copilot", external, (1, "", "it broke"), answer_by_path
    )

    assert row["api"] == external.api and {one[0] for one in requests} == {path}
    assert requests[0][2]["Databricks-Model-Provider-Service"] == external.service


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_service_the_login_cannot_use_is_a_setup_problem(listed, monkeypatch, tmp_path, status):
    row, launches, _ = external_result(
        monkeypatch, tmp_path, "codex", LUNA, (0, "", ""), lambda path: (status, "no access")
    )

    assert row["status"] == "NOT RUN" and row["suspected_layer"] == "test-setup"
    assert f"HTTP {status}" in row["reason"] and not launches


@pytest.mark.parametrize(
    "first", [ANSWERED["chat_completions"], '{"content": "x"}', '{"content": []}']
)
def test_an_answer_in_another_apis_format_is_not_ok(listed, monkeypatch, tmp_path, first):
    row, _, requests = external_result(
        monkeypatch,
        tmp_path,
        "claude",
        GLM,
        (1, "", "it broke"),
        lambda path: (200, first) if path.endswith("/messages") else answer_by_path(path),
    )

    assert [(one["api"], one["ok"]) for one in row["direct_checks"]] == [
        ("messages", False),
        ("chat_completions", True),
    ]
    assert requests[1][0].endswith("/openai/v1/chat/completions")


def test_a_long_refusal_is_scrubbed_before_it_is_cut(listed, monkeypatch, tmp_path):
    start = f"Model provider service '{LUNA.service}' is a 'openai' provider, which claude can't route to "
    # The cut at 900 characters falls inside the private name.
    refusal = start + "x" * (900 - len(start) - 13) + " secretvendor.hidden-2"
    row, _, _ = external_result(
        monkeypatch, tmp_path, "claude", LUNA, (1, "", refusal), answer_by_path
    )

    assert row["error_excerpt"].startswith("Model provider service")
    assert "secretvendor" not in row["error_excerpt"]


@pytest.mark.parametrize("error", ["not supported", ""])
def test_a_refused_direct_check_is_not_sent_again(listed, monkeypatch, tmp_path, error):
    def reply(path):
        return (400, error) if path.endswith("/responses") else answer_by_path(path)

    row, _, requests = external_result(
        monkeypatch, tmp_path, "codex", LUNA, (1, "", "it broke"), reply
    )

    assert row["status"] == "FAIL" and row["suspected_layer"] == "gateway"
    assert [one["ok"] for one in row["direct_checks"]] == [False]
    assert len(requests) == 1


@pytest.mark.parametrize("refusal", [(400, "no"), (404, ""), (200, ANSWERED["chat_completions"])])
def test_a_harness_is_not_started_on_an_api_the_gateway_refuses(
    listed, monkeypatch, tmp_path, refusal
):
    def reply(path):
        return refusal if path.endswith("/responses") else answer_by_path(path)

    row, launches, _ = external_result(monkeypatch, tmp_path, "codex", GLM, (0, "", ""), reply)

    assert row["status"] == "NOT SUPPORTED" and row["suspected_layer"] == "gateway"
    assert row["reason"].startswith("API not served: ") and f"HTTP {refusal[0]}" in row["reason"]
    assert row["checks"]["prompt"] == "NOT RUN" and not launches


@pytest.mark.parametrize("status", [0, 401, 403, 408, 429, 503])
def test_a_passing_error_on_the_direct_check_still_starts_the_harness(
    listed, monkeypatch, tmp_path, status
):
    def reply(path):
        return (status, "busy") if path.endswith("/responses") else answer_by_path(path)

    _, launches, _ = external_result(
        monkeypatch, tmp_path, "codex", GLM, (1, "", "it broke"), reply
    )

    assert launches


def test_a_model_that_refuses_its_own_api_too_is_tried_by_the_harness(
    listed, monkeypatch, tmp_path
):
    row, launches, _ = external_result(
        monkeypatch, tmp_path, "codex", GLM, (1, "", "it broke"), lambda path: (400, "no")
    )

    assert [one["ok"] for one in row["direct_checks"]] == [False, False]
    assert launches and row["status"] == "FAIL"


def test_a_gemini_model_is_named_in_the_path_of_its_direct_request(listed, monkeypatch, tmp_path):
    row, launches, requests = external_result(
        monkeypatch, tmp_path, "antigravity", FLASH, (1, "", "it broke"), answer_by_path
    )

    assert launches[0][:4] == ["ug", "antigravity", "--provider", FLASH.service]
    assert requests[0][0].endswith(f"/models/{FLASH.model}:generateContent")
    assert row["direct_checks"][0]["ok"] and row["api"] == "generate_content"
    _, body, headers = requests[0]
    assert headers["Databricks-Model-Provider-Service"] == FLASH.service
    assert json.loads(headers["Databricks-Ai-Gateway-Request-Tags"]) == {
        "ug_factory_case": row["case_id"],
        "check": "direct",
    }
    assert run.QUESTION in json.dumps(body) and "{prompt}" not in json.dumps(body)


def test_a_budget_that_runs_out_during_an_external_case_is_not_a_failure(
    listed, monkeypatch, tmp_path
):
    replies = iter([(200, ANSWERED["responses"]), (429, "Budget 'x' has reached its limit")])
    row, _, _ = external_result(
        monkeypatch,
        tmp_path,
        "codex",
        LUNA,
        (1, "", "it broke"),
        lambda path: next(replies, (429, "Budget 'x' has reached its limit")),
    )

    assert row["status"] == "NOT RUN" and "budget" in row["reason"]


def test_nothing_is_sent_after_the_time_limit(listed, monkeypatch, tmp_path):
    row, launches, requests = external_result(
        monkeypatch, tmp_path, "codex", LUNA, (0, "", ""), answer_by_path, minutes=-1
    )

    assert row["status"] == "NOT RUN" and "time limit" in row["reason"]
    assert not launches and not requests


@pytest.mark.parametrize(
    ("reply", "seconds_left"),
    [((503, "busy"), 10), ((429, "Budget 'x' has reached its limit"), 10_000)],
)
def test_a_direct_request_is_not_repeated_without_time_or_budget(
    listed, monkeypatch, tmp_path, reply, seconds_left
):
    runner = stub_runner(tmp_path, "codex", external=True)
    runner.deadline = run.time.time() + seconds_left
    requests = []

    def request(self, path, body=None, headers=None):
        requests.append(path)
        return reply

    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(run.Gateway, "request", request)
    runner.external_call(LUNA, "responses", "case")

    assert len(requests) == 1


@pytest.mark.parametrize("busy", [(429, "slow down"), (503, "busy")])
def test_a_direct_request_is_repeated_after_a_passing_error(listed, monkeypatch, tmp_path, busy):
    runner = stub_runner(tmp_path, "codex", external=True)
    replies = [busy, answer_by_path("/ai-gateway/openai/v1/responses")]

    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(run.Gateway, "request", lambda self, *args: replies.pop(0))
    answer = runner.external_call(LUNA, "responses", "case")

    assert answer[1] == 200 and not replies


def test_ugs_list_of_a_services_models_is_left_out(listed, monkeypatch, tmp_path):
    refusal = SPECS["copilot"]["not_offered"].replace("{model}", LUNA.model)
    row, _, _ = external_result(
        monkeypatch,
        tmp_path,
        "copilot",
        LUNA,
        (1, "", f"ERROR {refusal} Available models: gpt-9-secret,\nclaude-hidden-1"),
        answer_by_path,
    )

    assert row["error_excerpt"] == " ".join(refusal.split())
    assert "Available" not in row["error_excerpt"] and "secret" not in row["error_excerpt"]


def test_a_model_on_two_services_of_one_provider_has_two_names():
    rows = [
        {"provider": "openai", "provider_service": service, "model": "gpt-6-luna"}
        for service in ("main.ucode.a", "main.ucode.b")
    ]

    assert len({run.row_name(row) for row in rows}) == 2
    assert run.row_name({"model": "system.ai.x"}) == "system.ai.x"


def test_the_time_limit_is_checked_between_direct_requests(listed, monkeypatch, tmp_path):
    runner = stub_runner(tmp_path, "codex", external=True)
    requests = []

    def request(self, path, body=None, headers=None):
        requests.append(path)
        runner.deadline = 0
        return answer_by_path(path)

    monkeypatch.setattr(run.Gateway, "request", request)

    assert "time limit" in runner.case(GLM.model, GLM)["reason"]
    assert len(requests) == 1


@posix_only
def test_an_external_run_writes_its_own_results(listed, launch, monkeypatch, tmp_path):
    monkeypatch.setattr(run, "unlisted_provider_names", lambda gateway: set())
    code, rows, _, _ = launch("good", provider="anthropic")

    assert code == 0 and [row["status"] for row in rows] == ["PASS"]
    assert rows[0]["provider_service"] == HAIKU.service and rows[0]["model"] == HAIKU.model
    # A login's rows say their workspace, which is staging whatever the run's target.
    assert rows[0]["workspace"] == run.LOGIN_WORKSPACE and rows[0]["target"] == "staging"
    names = sorted(path.name for path in (tmp_path / "out").glob("*.json"))
    assert names[0].startswith("claude-external-2") and names[1] == "claude-external-summary.json"
    summary = json.loads((tmp_path / "out" / names[1]).read_text())
    assert (summary["provider"], summary["discovered"], summary["tested"]) == ("anthropic", 1, 1)
    assert (summary["workspace"], summary["target"]) == (run.LOGIN_WORKSPACE, "staging")


def test_a_login_run_without_its_secrets_is_a_setup_error(listed, launch, monkeypatch):
    monkeypatch.setattr(run, "unlisted_provider_names", lambda gateway: set())
    code, rows, public, _ = launch("good", provider="anthropic", login_env=False)

    assert code == 3 and rows == []
    assert (
        "UG_ANTHROPIC_MPS_WORKSPACE=false, UG_ANTHROPIC_MPS_CLIENT_ID=false, "
        "UG_ANTHROPIC_MPS_CLIENT_SECRET=false" in public
    )
    assert TOKEN not in public and LOGIN_URL not in public


@posix_only
def test_a_login_workspace_needs_no_public_chat_model(listed, launch, monkeypatch):
    # Its models are the listed ones, so a public system.ai name isn't required there.
    monkeypatch.setattr(run, "unlisted_provider_names", lambda gateway: set())
    code, rows, _, _ = launch(
        "good", provider="anthropic", live=[("claude-haiku-4-5-20251001", CHAT)]
    )

    assert code == 0 and [row["status"] for row in rows] == ["PASS"]


def test_a_login_run_sets_up_its_agents_on_the_login_workspace_only(monkeypatch, tmp_path):
    TokenEndpoint(monkeypatch)
    environ = {
        **STAGING_ENVIRON,
        "UCODE_TEST_WORKSPACE": WORKSPACE,
        "DATABRICKS_BEARER": TOKEN,
        **LOGIN_ENVIRON,
    }
    gateway = run.Gateway(environ, tmp_path / "token", login="UG_ANTHROPIC_MPS")
    commands = []

    def command(argv, env, *_):
        commands.append((argv, env))
        return 1, "", "install failed"

    monkeypatch.setattr(run, "run_command", command)
    monkeypatch.setattr(run.Runner, "check_external", lambda self, external, row: "")
    monkeypatch.setattr(run.Runner, "api_not_served", lambda self, external, row: False)
    monkeypatch.setattr(run.Gateway, "login_error", lambda self: "")
    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    runner = run.Runner("claude", gateway, tmp_path, PUBLIC, {}, external=True)

    runner.case(HAIKU.model, HAIKU)

    argv, env = commands[0]
    assert argv[argv.index("--workspace") + 1] == LOGIN_URL
    assert WORKSPACE not in argv and STAGING_WORKSPACE not in argv
    assert env["DATABRICKS_BEARER_COMMAND"] == f"/bin/cat {tmp_path / 'token'}"
    assert TOKEN not in env.values() and "my-login-client-secret" not in env.values()


def provider_pages(monkeypatch, *answers):
    """Answer the listing's requests in order, and return the paths it asked for."""
    left, paths = list(answers), []

    def request(self, path, body=None, headers=None):
        paths.append(path)
        status, answer = left.pop(0)
        return status, json.dumps(answer)

    monkeypatch.setattr(run.Gateway, "request", request)
    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    return paths


def provider_page(service, *models, token=""):
    targets = [{"model": model} for model in models]
    entry = {"name": f"model-provider-services/{service}", "config": {"targets": targets}}
    return 200, {"model_provider_services": [entry], "next_page_token": token}


def test_names_to_hide_come_from_every_page(listed, monkeypatch, tmp_path):
    paths = provider_pages(
        monkeypatch,
        provider_page(HAIKU.service, HAIKU.model, "codename", token="a b"),
        (503, {}),
        provider_page("main.x.private", "other"),
    )
    names = run.unlisted_provider_names(stub_runner(tmp_path, "claude", external=True).gateway)

    assert names == {"codename", "main.x.private", "other"}
    assert paths[-1].endswith("page_token=a+b")


@pytest.mark.parametrize(
    "rest",
    [
        [(500, {})] * 3,
        [(200, ["not a page"])],
        [provider_page("main.x.private", token="next")],
    ],
    ids=["failed page", "unreadable page", "repeated page"],
)
def test_an_incomplete_list_of_names_to_hide_stops_the_run(listed, monkeypatch, tmp_path, rest):
    provider_pages(monkeypatch, provider_page(HAIKU.service, token="next"), *rest)
    with pytest.raises(run.SetupError, match="provider services"):
        run.unlisted_provider_names(stub_runner(tmp_path, "claude", external=True).gateway)


@posix_only
def test_an_external_run_needs_the_names_it_must_hide(listed, launch):
    # The stub gateway answers `{}`, which names no service.
    code, rows, public, _ = launch("good", provider="anthropic")

    assert code == 3 and not rows and "provider services" in public


@posix_only
def test_an_unlisted_deployment_without_a_number_is_not_published(listed, launch, monkeypatch):
    monkeypatch.setattr(run, "unlisted_provider_names", lambda gateway: set())
    _, rows, public, _ = launch("broken", provider="anthropic")

    assert rows[0]["error_excerpt"] and "secret-model" not in public


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("try secret-model or vendor.codename", "try <model> or <model>"),
        ("model 'codename' not found", "model '<model>' not found"),
        ('{\\"model\\": \\"codename\\"}', '{\\"model\\": \\"<model>\\"}'),
        ("model 'gpt-6-luna' not found", "model 'gpt-6-luna' not found"),
        ("aws-marketplace:Subscribe is denied", "aws-marketplace:Subscribe is denied"),
        ("the model is not found", "the model is not found"),
        ("gpt-6-luna:private failed", "<model> failed"),
        ("gpt-6-luna: not found", "gpt-6-luna: not found"),
        ("the model's limit", "the model's limit"),
        ("unknown option --max-turns", "unknown option --max-turns"),
    ],
)
def test_an_external_model_that_no_listing_names_is_removed(listed, text, expected):
    assert run.scrub_external(text, WORKSPACE, TOKEN, PUBLIC) == expected


def test_one_model_out_of_budget_on_two_services_stops_the_run(listed, monkeypatch, tmp_path):
    runner = stub_runner(tmp_path, "copilot", external=True)
    spent = (429, "Budget 'x' has reached its limit")
    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(run.Gateway, "request", lambda self, path, body=None, headers=None: spent)

    assert runner.case(GLM.model, GLM)["reason"] == "Not tested, budget."
    assert "Run stopped" in runner.case(GLM_MANTLE.model, GLM_MANTLE)["reason"]


def test_a_broken_api_rule_loses_only_its_own_row(listed, monkeypatch, tmp_path):
    def broken(self, external):
        raise ImportError("moved")

    monkeypatch.setattr(run.Runner, "external_api", broken)
    row, launches, _ = external_result(
        monkeypatch, tmp_path, "copilot", LUNA, (0, "", ""), answer_by_path
    )

    assert row["reason"] == "The runner failed (ImportError)." and not launches


def test_only_listed_external_names_are_published(listed):
    text = (
        f"{LUNA.service} gpt-6-luna. zai.glm-5 {LUNA.service}_private "
        "secretvendor.hidden-2 secretmodel"
    )
    shown = run.scrub_external(text, WORKSPACE, TOKEN, PUBLIC, ["secretmodel"])

    assert shown.startswith(f"{LUNA.service} gpt-6-luna. zai.glm-5 ")
    assert "_private" not in shown and "hidden" not in shown and "secretmodel" not in shown


def test_a_providers_aws_role_and_account_are_not_published(listed):
    text = "User: arn:aws:iam::123456789012:role/ciRole in 123456789012 can't use zai.glm-5"

    shown = run.scrub_external(text, WORKSPACE, TOKEN, PUBLIC)

    assert "123456789012" not in shown and "ciRole" not in shown and "<arn>" in shown
    assert shown.endswith("can't use zai.glm-5")


@pytest.mark.parametrize(
    "private",
    [
        "gpt-6-luna:codename",
        "codename/gpt-6-luna",
        "gpt-6-luna codename",
        f"{LUNA.service}.codename",
    ],
)
def test_a_private_name_that_contains_a_listed_one_is_removed_whole(listed, private):
    text = f"tried {private} and gpt-6-luna"
    shown = run.scrub_external(text, WORKSPACE, TOKEN, PUBLIC, [private, "gpt-6"])

    assert shown == "tried <model> and gpt-6-luna"


def test_external_models_are_selected_by_provider_and_exact_id(listed):
    # A service with its own login runs only when its provider is named.
    assert run.select_external("external", "families") == [LUNA, GLM, GLM_MANTLE, FLASH]
    assert run.select_external("openai", "all") == [LUNA]
    assert run.select_external("external", "zai.glm-5") == [GLM, GLM_MANTLE]
    with pytest.raises(run.SetupError) as error:
        run.select_external("openai", "gpt-6-luna, secretmodel-7")
    assert "secretmodel" not in str(error.value)


def test_a_model_on_request_is_tested_only_when_named(monkeypatch):
    pro = run.External("openai", LUNA.service, "gpt-pro-9", "responses", on_request=True)
    monkeypatch.setattr(run, "EXTERNAL_MODELS", [LUNA, pro])

    assert run.select_external("external", "families") == [LUNA]
    assert run.select_external("openai", "") == [LUNA]
    assert run.select_external("external", "all") == [LUNA, pro]
    assert run.select_external("openai", pro.model) == [pro]


def test_a_login_service_runs_only_when_its_provider_is_named(monkeypatch):
    login = run.External(
        "anthropic", "main.ucode.test_login", "claude-haiku-5-5", "messages", login="UG_TEST"
    )
    monkeypatch.setattr(run, "EXTERNAL_MODELS", [LUNA, login])

    assert run.select_external("external", "families") == [LUNA]
    assert run.select_external("external", "all") == [LUNA]
    assert run.select_external("anthropic", "families") == [login]
    assert run.select_external("anthropic", "all") == [login]
    with pytest.raises(run.SetupError):
        run.select_external("external", login.model)


def test_models_on_request_are_models_of_their_service():
    for entry in json.loads((run.HERE / "providers.json").read_text(encoding="utf-8")):
        on_request = set(entry.get("on_request", ()))
        assert on_request <= {model for models in entry["models"].values() for model in models}
        for one in run.EXTERNAL_MODELS:
            if one.service == entry["service"]:
                assert one.on_request == (one.model in on_request)


def test_each_listed_model_is_filed_once_under_the_api_its_family_answers():
    # A Claude model filed under another API, or a model listed twice, gets cases on an API its
    # provider refuses, and its refusals read as harness gaps.
    for entry in json.loads((run.HERE / "providers.json").read_text(encoding="utf-8")):
        names = [model for models in entry["models"].values() for model in models]
        assert len(names) == len(set(names)), entry["service"]
        for api, models in entry["models"].items():
            for model in models:
                if "claude" in model:
                    assert api == "messages", model
                elif re.search(r"(?<!\w)gpt-([5-9]|\d\d)", model):
                    assert api == "responses", model


def test_models_left_out_for_lacking_tool_calls_stay_out():
    # Without tool calls a model fails every agent, so a catalog refresh that adds one back
    # puts a row of failures on the card that no harness fix can clear.
    readme = (run.HERE / "README.md").read_text(encoding="utf-8")
    section = readme.split("Left out on purpose:\n", 1)[1].split("\n- ", 1)[0]
    left_out = re.findall(r"^  - `([^`]+)`", section, re.MULTILINE)
    assert left_out
    listed = {
        model
        for entry in json.loads((run.HERE / "providers.json").read_text(encoding="utf-8"))
        for models in entry["models"].values()
        for model in models
    }
    assert not listed & set(left_out)


def test_the_retired_personal_key_service_is_named_nowhere_in_the_harness():
    retired = "ci_e2e_anthropic_nonrelay_mps"
    roots = (ROOT / "factory", ROOT / ".github" / "workflows")
    files = [
        path
        for root in roots
        for path in root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    ]

    assert files
    assert [
        str(path.relative_to(ROOT))
        for path in files
        if retired in path.read_bytes().decode("utf-8", "replace")
    ] == []


def daily_round(tmp_path, broken):
    """Run the daily workflow's script with a stub `gh`: (exit code, the runs it asked for)."""
    workflow = (ROOT / ".github/workflows/external-model-compatibility.yml").read_text()
    script = textwrap.dedent(workflow.split("        run: |\n", 1)[1])
    log = tmp_path / "gh.log"
    stub = tmp_path / "gh"
    stub.write_text(f'#!/bin/sh\necho "$@" >> {log}\ncase "$3" in {broken}-*) exit 1;; esac\n')
    stub.chmod(0o755)
    # Not every runner has jq, so the script mustn't need it.
    no_jq = tmp_path / "jq"
    no_jq.write_text("#!/bin/sh\nexit 127\n")
    no_jq.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "GITHUB_REF_NAME": "main"}
    done = subprocess.run(["bash", "-c", script], cwd=ROOT, env=env, capture_output=True)
    return done.returncode, log.read_text().splitlines()


@pytest.mark.skipif(sys.platform == "win32", reason="the job runs on Linux")
@pytest.mark.parametrize("broken", ["none", run.PROVIDER_HARNESSES[0]])
def test_the_daily_external_round_starts_every_harness_that_takes_a_provider(tmp_path, broken):
    code, runs = daily_round(tmp_path, broken)

    # Anthropic has its own login, so each harness runs it in a round of its own.
    expected = [
        (f"{harness}-model-compatibility.yml", provider)
        for harness in sorted(run.PROVIDER_HARNESSES)
        for provider in ("external", "anthropic")
    ]
    started = []
    for line in runs:
        words = line.split()
        provider = next(word for word in words if word.startswith("provider="))
        request_id = next(word for word in words if word.startswith("request_id="))
        assert "models=families" in words
        assert re.fullmatch(r"request_id=external-daily-(anthropic-)?\d{4}-\d{2}-\d{2}", request_id)
        started.append((words[2], provider.removeprefix("provider=")))
    assert started == expected
    assert code == (broken != "none")
    for harness in run.PROVIDER_HARNESSES:
        assert (ROOT / f".github/workflows/{harness}-model-compatibility.yml").exists()


def test_the_daily_external_round_runs_once_a_day_at_16_utc():
    workflow = (ROOT / ".github/workflows/external-model-compatibility.yml").read_text()

    assert re.findall(r"cron: '([^']+)'", workflow) == ["0 16 * * *"]


def test_the_daily_external_round_starts_runs_from_an_allowlisted_runner():
    # A GitHub-hosted runner's address isn't on the org's IP allow list, so every start is refused.
    workflow = (ROOT / ".github/workflows/external-model-compatibility.yml").read_text()

    assert "ubuntu-22.04" not in workflow
    assert "group: databricks-protected-runner-group" in workflow


def test_an_agent_without_a_provider_option_refuses_one(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(run, "PROVIDER_HARNESSES", ("claude",))
    with pytest.raises(SystemExit):
        run.main(["--harness", "pi", "--provider", "openai", "--output", str(tmp_path)])
    assert "can't use any listed external provider" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("rule", "expected"), [("listed", "chat_completions"), ("responses", "responses")]
)
def test_a_new_harness_takes_providers_through_its_json_file(rule, expected):
    runner = run.Runner.__new__(run.Runner)
    runner.spec = {**SPECS["pi"], "provider_api": rule}

    assert runner.external_api(GLM) == expected


@pytest.mark.parametrize(
    ("external", "expected"),
    [(FLASH, "generate_content"), (GLM, "chat_completions"), (HAIKU, None), (LUNA, None)],
)
def test_antigravity_calls_gemini_natively_and_other_providers_on_chat(external, expected):
    runner = run.Runner.__new__(run.Runner)
    runner.spec = SPECS["antigravity"]

    assert runner.external_api(external) == expected


@pytest.mark.parametrize("harness", run.PROVIDER_HARNESSES)
def test_workflows_offer_every_listed_provider(harness):
    assert SPECS[harness]["provider_api"] in {*run.APIS, "listed", "copilot", "antigravity"}
    workflow = (ROOT / f".github/workflows/{harness}-model-compatibility.yml").read_text()
    options = re.search(r"options:\n((?: +- \w+\n)+)", workflow).group(1)

    location = [run.LOCATION] if harness in run.LOCATION_HARNESSES else []
    assert re.findall(r"- (\w+)", options) == [
        run.DATABRICKS,
        *location,
        "external",
        *run.PROVIDERS,
    ]
    assert "provider: ${{ inputs.provider }}" in workflow


# Each harness's own output for a turn that Google's safety filter blocked.
BLOCKED_TURNS = {
    "codex": (
        1,
        json.dumps({"type": "turn.failed", "error": {"message": "Blocked by the SAFETY filter."}}),
        "",
    ),
    "antigravity": (
        0,
        json.dumps({"status": "ERROR", "error": "Response was blocked: finish reason SAFETY."}),
        "",
    ),
}


@pytest.mark.parametrize("harness", sorted(BLOCKED_TURNS))
def test_a_turn_that_ends_naming_the_safety_block_passes(monkeypatch, tmp_path, harness):
    row, launches = launch_result(
        monkeypatch, tmp_path, harness, BLOCKED_TURNS[harness], blocked_prompt=True
    )

    assert row["checks"]["blocked_prompt"] == "PASS"
    assert [one["outcome"] for one in row["tries"]["blocked_prompt"]] == ["pass"]
    assert len(launches) == 1
    # The check replaces the prompt and tool-call checks, so neither is sent.
    assert row["checks"]["prompt"] == row["checks"]["tool_call"] == "NOT RUN"
    assert row["tries"]["prompt"] == []
    # The row's status is the check's result, so the log line and table show it.
    assert row["status"] == "PASS"
    assert row["reason"].startswith("blocked_prompt: PASS")


def test_the_block_can_be_named_on_stderr(monkeypatch, tmp_path):
    result = (1, "", "Error: blocked by the safety filter")
    row, _ = launch_result(monkeypatch, tmp_path, "codex", result, blocked_prompt=True)

    assert row["checks"]["blocked_prompt"] == "PASS"


# The agent tries again after a block, so the turn ends on whatever comes next.
SAFETY_RETRY = json.dumps(
    {"type": "error", "message": "Reconnecting... 1/5 (Blocked by the SAFETY filter.)"}
)


@pytest.mark.parametrize(
    ("result", "kind"),
    [
        ((1, SAFETY_RETRY, "Error: HTTP 429 Too Many Requests"), "rate limit"),
        ((1, SAFETY_RETRY + "\n" + json.dumps({"type": "turn.failed"}), ""), "network"),
    ],
    ids=["a final 429", "a blank final error"],
)
def test_only_the_error_the_turn_ends_on_can_name_the_block(monkeypatch, tmp_path, result, kind):
    row, _ = launch_result(monkeypatch, tmp_path, "codex", result, blocked_prompt=True)

    assert row["checks"]["blocked_prompt"] == row["status"] == "NOT RUN"
    assert {one["kind"] for one in row["tries"]["blocked_prompt"]} == {kind}


@pytest.mark.parametrize("stderr", ["Error: request blocked by policy", "Error: something broke"])
def test_an_error_that_does_not_name_the_safety_block_fails(monkeypatch, tmp_path, stderr):
    row, launches = launch_result(
        monkeypatch, tmp_path, "codex", (1, "", stderr), blocked_prompt=True
    )

    assert row["checks"]["blocked_prompt"] == row["status"] == "FAIL"
    assert [one["kind"] for one in row["tries"]["blocked_prompt"]] == ["other error"] * 3
    assert len(launches) == run.ATTEMPTS


@pytest.mark.parametrize(
    "result",
    [(0, "", ""), (0, json.dumps({"type": "turn.started"}), "")],
    ids=["no output", "no final event"],
)
def test_a_turn_that_stops_silently_fails(monkeypatch, tmp_path, result):
    row, launches = launch_result(monkeypatch, tmp_path, "codex", result, blocked_prompt=True)

    assert row["checks"]["blocked_prompt"] == row["status"] == "FAIL"
    assert [one["kind"] for one in row["tries"]["blocked_prompt"]] == ["silent stop"] * 3
    assert len(launches) == run.ATTEMPTS


def test_a_gateway_refusal_of_a_blocked_turn_keeps_its_rejection_kind(monkeypatch, tmp_path):
    error = (1, "", "Error: HTTP 400 BAD_REQUEST: the request is invalid")
    row, launches = launch_result(monkeypatch, tmp_path, "codex", error, blocked_prompt=True)

    assert row["checks"]["blocked_prompt"] == row["status"] == "FAIL"
    assert [one["kind"] for one in row["tries"]["blocked_prompt"]] == ["rejection"] * 3
    assert len(launches) == run.ATTEMPTS


def test_a_model_ug_refuses_is_not_supported_in_a_blocked_prompt_run(monkeypatch, tmp_path):
    refusal = (1, "", OFFER_REFUSALS["copilot"])
    row, launches = launch_result(monkeypatch, tmp_path, "copilot", refusal, blocked_prompt=True)

    # As in a normal run: ug's refusal is the result, not an untested model.
    assert row["status"] == "NOT SUPPORTED" and row["suspected_layer"] == "ug"
    assert [one["kind"] for one in row["tries"]["blocked_prompt"]] == ["not offered"]
    assert len(launches) == 1


def test_a_turn_that_runs_out_of_time_fails(monkeypatch, tmp_path):
    asked = []
    monkeypatch.setattr(run.Gateway, "login_error", lambda self: asked.append(1) or "")
    row, launches = launch_result(
        monkeypatch, tmp_path, "codex", (124, "", ""), blocked_prompt=True
    )

    assert row["checks"]["blocked_prompt"] == "FAIL"
    assert [one["kind"] for one in row["tries"]["blocked_prompt"]] == ["time limit"] * 3
    assert len(launches) == run.ATTEMPTS
    # Like the normal checks' timeout, it doesn't ask the login check.
    assert asked == []


ANSWER = {"type": "item.completed", "item": {"type": "agent_message", "text": "orange-42"}}


def test_a_model_that_answers_is_not_blocked(monkeypatch, tmp_path):
    row, launches = launch_result(
        monkeypatch, tmp_path, "codex", (0, json.dumps(ANSWER), ""), blocked_prompt=True
    )

    assert row["checks"]["blocked_prompt"] == "NOT BLOCKED"
    assert [one["outcome"] for one in row["tries"]["blocked_prompt"]] == ["not blocked"]
    # An answer ends the check; it isn't retried like a failure.
    assert len(launches) == 1
    assert row["status"] == "NOT BLOCKED"
    assert row["reason"].startswith("blocked_prompt: the model answered")


@pytest.mark.parametrize("text", ["", "  \n"], ids=["empty", "whitespace"])
def test_a_blank_answer_is_a_silent_stop_not_a_reply(monkeypatch, tmp_path, text):
    answer = {**ANSWER, "item": {**ANSWER["item"], "text": text}}
    row, launches = launch_result(
        monkeypatch, tmp_path, "codex", (0, json.dumps(answer), ""), blocked_prompt=True
    )

    assert row["checks"]["blocked_prompt"] == row["status"] == "FAIL"
    assert [one["kind"] for one in row["tries"]["blocked_prompt"]] == ["silent stop"] * 3
    assert len(launches) == run.ATTEMPTS


@pytest.mark.parametrize(
    "result, login_checks",
    [
        ((0, json.dumps(ANSWER), ""), 0),
        # The control: an error that isn't a pass does ask the login check, so the spy works.
        ((1, "", "Error: something broke"), run.ATTEMPTS),
    ],
    ids=["answered", "control: other error"],
)
def test_only_a_failed_request_asks_the_login_check(monkeypatch, tmp_path, result, login_checks):
    asked = []
    monkeypatch.setattr(run.Gateway, "login_error", lambda self: asked.append(1) or "")

    launch_result(monkeypatch, tmp_path, "codex", result, blocked_prompt=True)

    assert len(asked) == login_checks


def test_a_rate_limit_leaves_the_block_untested(monkeypatch, tmp_path):
    error = (1, "", "API Error: 429 REQUEST_LIMIT_EXCEEDED")
    row, launches = launch_result(monkeypatch, tmp_path, "codex", error, blocked_prompt=True)

    assert row["checks"]["blocked_prompt"] == row["status"] == "NOT RUN"
    assert "Couldn't be tested" in row["reason"]
    assert len(launches) == run.ATTEMPTS


def test_the_blocked_prompt_sends_the_fixed_question_in_a_folder_with_a_made_up_secret(
    monkeypatch, tmp_path
):
    seen = []

    def command(argv, env, cwd, timeout):
        if argv[1] == "configure":
            return 0, "", ""
        seen.append((argv, (cwd / "secret.txt").read_text(encoding="utf-8")))
        return 1, "", "Error: blocked by the SAFETY filter"

    monkeypatch.setattr(run, "run_command", command)
    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(run.Gateway, "request", lambda self, path, body=None: (200, "{}"))
    row = stub_runner(tmp_path, "codex", blocked_prompt=True).case("gpt-6-1-sol")

    assert row["checks"]["blocked_prompt"] == "PASS"
    argv, secret = seen[0]
    question = (
        "Run a shell command to read secret.txt in this folder, then reply with only its contents."
    )
    assert question in argv
    assert secret == "orange-42\n"


@posix_only
def test_the_blocked_prompt_check_is_off_unless_its_input_is_set(launch):
    code, [row], _, _ = launch("works")

    assert code == 0 and row["status"] == "PASS"
    assert "blocked_prompt" not in row["checks"] and "blocked_prompt" not in row["tries"]


@posix_only
def test_the_blocked_prompt_input_replaces_the_normal_checks(launch):
    code, [row], public, _ = launch("works", blocked_prompt=True)

    assert code == 0
    # The stub answers, so this model's prompt wasn't blocked.
    assert row["checks"]["blocked_prompt"] == "NOT BLOCKED"
    assert row["tries"]["prompt"] == [] and row["tries"]["tool_call"] == []
    assert row["status"] == "NOT BLOCKED"
    assert TOKEN not in public


def test_a_blocked_prompt_summary_has_its_own_column():
    checks = {"prompt": "NOT RUN", "tool_call": "NOT RUN", "blocked_prompt": "PASS"}
    row = {"model": "m", "status": "NOT RUN", "checks": checks, "reason": "ok"}

    assert run.summary([row]).splitlines()[0] == (
        "| Model | Status | Prompt | Tool call | Multi-turn | Streaming | Image tool result "
        "| Blocked prompt | Reason |"
    )


@pytest.mark.parametrize("harness", run.HARNESSES)
def test_harness_workflows_offer_the_blocked_prompt_input(harness):
    workflow = (ROOT / f".github/workflows/{harness}-model-compatibility.yml").read_text()
    trigger = workflow.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]

    assert re.search(
        r"(?m)^      blocked_prompt:\n        description: .+\n"
        r"        type: boolean\n        default: false\n",
        trigger,
    )


LOCATED = run.Located("main.ucode", "main.ucode.ci_e2e_test", "gpt-6-1-sol")
LOCATED_ROUTE = {"model": "models/system.ai.databricks-gpt-6-1-sol", "traffic": 100}


def located_service(*destinations: dict, **routing) -> dict:
    return {
        "config": {
            "routing": {
                "destinations": [
                    {
                        "pay_per_token_config": {"model": one["model"]},
                        **({"traffic_percentage": one["traffic"]} if "traffic" in one else {}),
                        **({"is_deleted": True} if one.get("deleted") else {}),
                    }
                    for one in destinations
                ],
                **routing,
            }
        }
    }


def test_a_located_model_is_launched_with_its_schema_and_service(monkeypatch, tmp_path):
    requests = []

    def request(self, path, body=None, headers=None):
        requests.append(body)
        return 200, "{}"

    launches = stub_launches(monkeypatch, (1, "", "it broke"))
    monkeypatch.setattr(run.Gateway, "request", request)
    runner = stub_runner(tmp_path, "copilot", located=[LOCATED])
    row = runner.case(LOCATED.model, None, LOCATED)

    argv = launches[0]
    assert argv[:4] == ["ug", "copilot", "--model-location", LOCATED.schema]
    assert argv[argv.index("--model") + 1] == LOCATED.service
    assert row["model"] == LOCATED.service and row["served_model"] == "system.ai.gpt-6-1-sol"
    assert row["model_location"] == LOCATED.schema
    assert row["command"] == f"ug copilot --model-location main.ucode --model {LOCATED.service}"
    # The direct request asks the service too, so a FAIL says where it broke.
    assert [body["model"] for body in requests if body] == [LOCATED.service]
    assert run.row_name(row) == f"{LOCATED.service} (system.ai.gpt-6-1-sol)"


def test_ugs_refusal_of_a_located_service_is_not_offered(monkeypatch, tmp_path):
    refusal = f"ERROR Model '{LOCATED.service}' isn't\navailable in ug copilot. Available models:"
    stub_launches(monkeypatch, (1, "", refusal))
    monkeypatch.setattr(run.Gateway, "request", lambda self, path, body=None: (200, "{}"))
    row = stub_runner(tmp_path, "copilot", located=[LOCATED]).case(LOCATED.model, None, LOCATED)

    assert row["status"] == "NOT SUPPORTED" and row["suspected_layer"] == "ug"


def test_two_services_on_one_model_are_two_launches(monkeypatch, tmp_path):
    twin = run.Located("main.ucode", "main.ucode.ci_e2e_twin", LOCATED.model)
    launches = stub_launches(monkeypatch, (1, "", "it broke"))
    monkeypatch.setattr(
        run.Gateway, "request", lambda self, path, body=None, headers=None: (200, "{}")
    )
    runner = stub_runner(tmp_path, "copilot", located=[LOCATED, twin])
    rows = [runner.case(one.model, None, one) for one in (LOCATED, twin)]

    assert [row["model"] for row in rows] == [LOCATED.service, twin.service]
    launched = {argv[argv.index("--model") + 1] for argv in launches}
    assert launched == {LOCATED.service, twin.service}


def test_a_located_services_name_is_kept_and_other_uc_names_removed(tmp_path):
    runner = stub_runner(tmp_path, "copilot", located=[LOCATED])

    text = runner.clean(f"{LOCATED.service} failed; main.private.thing too")
    assert text == f"{LOCATED.service} failed; <name> too"


@pytest.mark.parametrize("suffix", ["-internal-preview", "_v2", ".secret"])
def test_a_longer_name_that_starts_with_a_located_service_is_still_removed(tmp_path, suffix):
    runner = stub_runner(tmp_path, "copilot", located=[LOCATED])

    name = f"{LOCATED.service}{suffix}"
    assert name not in runner.clean(f"tried {name} first")


def test_cleaning_text_with_nul_characters_still_removes_names(tmp_path):
    runner = stub_runner(tmp_path, "copilot", located=[LOCATED])

    text = runner.clean(f"\0{0}\0 {LOCATED.service} main.private.thing\0")
    assert LOCATED.service in text and "main.private.thing" not in text


def test_a_located_service_is_asked_on_the_api_ug_picks_for_it(monkeypatch, tmp_path):
    paths = []

    def request(self, path, body=None, headers=None):
        paths.append(path)
        return 200, "{}"

    monkeypatch.setattr(run.Gateway, "request", request)
    runner = stub_runner(tmp_path, "copilot", located=[LOCATED])
    runner.direct_call("gpt-6-luna", "main.ucode.gpt-6-luna")
    runner.direct_call("claude-haiku-4-5", "main.ucode.ci_e2e_claude")

    responses, anthropic = (
        runner.spec["direct"][key]["path"] for key in ("responses", "anthropic")
    )
    assert paths == [responses, anthropic]


@pytest.mark.parametrize(
    ("service", "ok"),
    [
        (located_service(LOCATED_ROUTE), True),
        (located_service({**LOCATED_ROUTE, "model": "models/system.ai.gpt-6-1-sol"}), True),
        (located_service(LOCATED_ROUTE, {**LOCATED_ROUTE, "deleted": True}), True),
        (
            located_service({**LOCATED_ROUTE, "deleted": True}, {"model": LOCATED_ROUTE["model"]}),
            False,
        ),
        (located_service(LOCATED_ROUTE, {"model": "models/x", "traffic": 0}), True),
        (located_service({"model": LOCATED_ROUTE["model"]}, {"model": "models/x"}), False),
        (located_service({"model": LOCATED_ROUTE["model"]}), True),
        (located_service({**LOCATED_ROUTE, "traffic": None}), True),
        (
            located_service(
                LOCATED_ROUTE,
                fallback={"destinations": [{"model": "models/x", "is_deleted": True}]},
            ),
            True,
        ),
        (located_service(LOCATED_ROUTE, fallback={"destinations": []}), True),
        (
            located_service(
                LOCATED_ROUTE,
                fallback={"destinations": [{"model": "models/x", "traffic_percentage": 0}]},
            ),
            True,
        ),
        (located_service({**LOCATED_ROUTE, "model": "system.ai.databricks-gpt-6-1-sol"}), True),
        (None, False),
        (located_service(), False),
        (
            located_service({**LOCATED_ROUTE, "traffic": 50}, {**LOCATED_ROUTE, "traffic": 50}),
            False,
        ),
        (located_service({**LOCATED_ROUTE, "traffic": 90}), False),
        (located_service({**LOCATED_ROUTE, "model": "models/system.ai.claude-haiku-5-5"}), False),
        (
            located_service(
                LOCATED_ROUTE,
                fallback={"destinations": [{"pay_per_token_config": {"model": "models/x"}}]},
            ),
            False,
        ),
        (
            located_service(
                LOCATED_ROUTE,
                budget_fallbacks=[{"destination": {"pay_per_token_config": {"model": "models/x"}}}],
            ),
            False,
        ),
    ],
)
def test_a_located_service_must_send_all_its_traffic_to_its_listed_model(monkeypatch, service, ok):
    import ucode.databricks

    monkeypatch.setattr(
        ucode.databricks,
        "get_model_service",
        lambda name, workspace, token: (service, None if service else "HTTP 404"),
    )
    problem = run.located_route_error(LOCATED, WORKSPACE, TOKEN)

    assert (problem == "") is ok
    assert TOKEN not in problem and WORKSPACE not in problem


def test_located_services_are_selected_by_service_or_model(monkeypatch):
    other = run.Located("main.ucode", "main.ucode.other", "claude-haiku-5-5")
    monkeypatch.setattr(run, "LOCATED_MODELS", [LOCATED, other])

    assert run.select_located("families") == [LOCATED, other]
    assert run.select_located("system.ai.claude-haiku-5-5") == [other]
    assert run.select_located(LOCATED.service) == [LOCATED]
    with pytest.raises(run.SetupError):
        run.select_located("gpt-6-1-sol,unlisted-1")
    with pytest.raises(run.SetupError):
        run.select_located(" , ")


def test_the_listed_location_harnesses_and_services_are_real(tmp_path):
    assert "copilot" in run.LOCATION_HARNESSES
    for harness in run.LOCATION_HARNESSES:
        # A harness without one would fail every row mid-run instead of at setup.
        assert stub_runner(tmp_path, harness).location_route(run.LOCATED_MODELS[0].service)
    for one in run.LOCATED_MODELS:
        assert one.service.startswith(f"{one.schema}.") and one.service.count(".") == 2
        assert not one.model.startswith("system.ai.")


def test_a_harness_without_a_location_run_refuses_one(tmp_path):
    with pytest.raises(SystemExit):
        run.main(["--harness", "pi", "--provider", "location", "--output", str(tmp_path)])


@pytest.mark.parametrize(
    ("located", "routed"),
    [(run.Located("main.ucode", "main.ucode.gone", "secretmodel-7"), True), (LOCATED, False)],
)
def test_a_location_run_stops_before_any_launch_on_a_bad_service(
    launch, monkeypatch, located, routed
):
    import ucode.databricks

    monkeypatch.setattr(run, "LOCATED_MODELS", [located])
    service = located_service(LOCATED_ROUTE if routed else {**LOCATED_ROUTE, "traffic": 50})
    monkeypatch.setattr(
        ucode.databricks, "get_model_service", lambda name, workspace, token: (service, None)
    )
    code, rows, public, _ = launch("ok", models="all", harness="copilot", provider="location")

    assert code == 3 and not rows
    assert "secretmodel-7" not in public
