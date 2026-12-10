"""Focused tests for scripts/mock_llm engine, loopback server, and UG mock routing."""

from __future__ import annotations

import http.server
import json
import ssl
import threading
import urllib.error
import urllib.request

import httpx
import pytest

from scripts.mock_llm.client import MockLlmClient, when
from scripts.mock_llm.engine import MockLlmEngine, classify_inference_endpoint
from scripts.mock_llm.gateway import MockGateway, classify_endpoint
from scripts.mock_llm.redaction import redact_text
from scripts.mock_llm.server import LoopbackMockLlmServer
from scripts.mock_llm.snapshots import SNAPSHOT_WHITELIST_GROUPS, SnapshotStore
from scripts.mock_llm.summarize_network_calls import summarize
from ucode.databricks import (
    build_copilot_base_url,
    build_opencode_base_urls,
    build_pi_base_urls,
    build_tool_base_url,
)


def test_classify_inference_endpoint():
    assert (
        classify_inference_endpoint("POST", "/ai-gateway/anthropic/v1/messages")
        == "anthropic_messages"
    )
    assert (
        classify_inference_endpoint("POST", "/ai-gateway/anthropic/v1/messages/count_tokens")
        == "anthropic_count_tokens"
    )
    assert (
        classify_inference_endpoint("POST", "/ai-gateway/codex/v1/responses") == "openai_responses"
    )
    assert classify_inference_endpoint("POST", "/v1/responses") == "openai_responses"
    assert (
        classify_inference_endpoint("POST", "/ai-gateway/mlflow/v1/chat/completions")
        == "openai_chat_completions"
    )
    assert (
        classify_inference_endpoint(
            "POST", "/ai-gateway/gemini/v1beta/models/gemini-2.5:generateContent"
        )
        == "gemini_generate"
    )
    assert (
        classify_inference_endpoint(
            "POST", "/ai-gateway/gemini/v1beta/models/gemini-2.5:streamGenerateContent?alt=sse"
        )
        == "gemini_stream"
    )
    # Control-plane endpoints must NOT be intercepted
    assert classify_inference_endpoint("GET", "/ai-gateway/anthropic/v1/models") is None
    assert classify_inference_endpoint("POST", "/ai-gateway/routing/v1/routes:select") is None
    assert classify_inference_endpoint("POST", "/ai-gateway/routing/v1/routes:validate") is None
    assert classify_inference_endpoint("POST", "/ai-gateway/otel/v1/traces") is None
    assert (
        classify_inference_endpoint(
            "POST", "/api/ai-gateway/v2/coding-agent-configs:recommendModel"
        )
        is None
    )


def test_engine_anthropic_file_read_then_final_answer():
    engine = MockLlmEngine()
    turn1_req = {
        "model": "system.ai.claude-haiku-4-5",
        "stream": True,
        "tools": [
            {
                "name": "Read",
                "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}},
            }
        ],
        "messages": [
            {
                "role": "user",
                "content": "Read the local file /tmp/input-abc123.txt using a tool. Reply with only its contents.",
            }
        ],
    }
    r1 = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(turn1_req).encode(),
    )
    assert r1.status_code == 200
    body1 = r1.body.decode()
    assert '"name":"Read"' in body1
    assert "/tmp/input-abc123.txt" in body1

    turn2_req = {
        "model": "system.ai.claude-haiku-4-5",
        "stream": False,
        "tools": turn1_req["tools"],
        "messages": [
            turn1_req["messages"][0],
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Read",
                        "input": {"file_path": "/tmp/input-abc123.txt"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": "     1→secret-val-999\n",
                    }
                ],
            },
        ],
    }
    r2 = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(turn2_req).encode(),
    )
    payload2 = json.loads(r2.body)
    assert payload2["content"] == [{"type": "text", "text": "secret-val-999"}]


def test_engine_codex_subagent_spawn_wait_and_child_calc():
    engine = MockLlmEngine()
    parent_prompt = (
        'Please spawn exactly one subagent with task name "ug_42" to calculate 1+2. '
        'Tell the subagent to reply exactly "ug_42=<n>". Do not calculate it yourself.'
    )
    tools = [
        {
            "type": "function",
            "name": "spawn_agent",
            "parameters": {"type": "object", "properties": {"prompt": {"type": "string"}}},
        },
        {
            "type": "function",
            "name": "wait",
            "parameters": {"type": "object", "properties": {"ids": {"type": "array"}}},
        },
    ]
    r_spawn = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-6-luna",
                "stream": False,
                "tools": tools,
                "input": [{"role": "user", "content": parent_prompt}],
            }
        ).encode(),
    )
    p_spawn = json.loads(r_spawn.body)
    assert p_spawn["output"][0]["type"] == "function_call"
    assert p_spawn["output"][0]["name"] == "spawn_agent"
    child_prompt = json.loads(p_spawn["output"][0]["arguments"])["prompt"]

    # Child turn executes directly without spawning recursively
    r_child = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-6-sol",
                "stream": False,
                "tools": tools,
                "input": [{"role": "user", "content": child_prompt}],
            }
        ).encode(),
    )
    p_child = json.loads(r_child.body)
    assert p_child["output"][0]["content"][0]["text"] == "ug_42=3"

    # Parent calls wait after spawn_agent
    r_wait = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-6-luna",
                "stream": False,
                "tools": tools,
                "input": [
                    {"role": "user", "content": parent_prompt},
                    {
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "spawn_agent",
                        "arguments": p_spawn["output"][0]["arguments"],
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call_1",
                        "output": '{"agent_id":"019d0000-0000-7000-8000-000000000001"}',
                    },
                ],
            }
        ).encode(),
    )
    p_wait = json.loads(r_wait.body)
    assert p_wait["output"][0]["name"] == "wait"
    assert json.loads(p_wait["output"][0]["arguments"]) == {
        "ids": ["019d0000-0000-7000-8000-000000000001"]
    }


def test_engine_mcp_and_skill_flows():
    engine = MockLlmEngine()
    # Multi-MCP fixture call + receipt
    tools = [
        {
            "name": "mcp__fixture_metadata__describe_fixture",
            "input_schema": {"type": "object", "properties": {"run_id": {"type": "string"}}},
        },
        {
            "name": "mcp__fixture_reader__read_fixture",
            "input_schema": {"type": "object", "properties": {"run_id": {"type": "string"}}},
        },
    ]
    prompt = (
        "Use these read-only MCP tools: call describe_fixture and read_fixture with "
        "run_id=run99; do not use shell commands; reply with only: complete run99."
    )
    r1 = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "claude",
                "stream": False,
                "tools": tools,
                "messages": [{"role": "user", "content": prompt}],
            }
        ).encode(),
    )
    blocks1 = json.loads(r1.body)["content"]
    assert [b["name"] for b in blocks1] == [
        "mcp__fixture_metadata__describe_fixture",
        "mcp__fixture_reader__read_fixture",
    ]
    assert blocks1[0]["input"] == {"run_id": "run99"}

    r2 = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "claude",
                "stream": False,
                "tools": tools,
                "messages": [
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": blocks1},
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": blocks1[0]["id"],
                                "content": "ok1",
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": blocks1[1]["id"],
                                "content": "ok2",
                            },
                        ],
                    },
                ],
            }
        ).encode(),
    )
    assert json.loads(r2.body)["content"] == [{"type": "text", "text": "complete run99"}]


def test_loopback_server_intercepts_inference_and_forwards_control_plane(tmp_path):
    upstream_seen: list[tuple[str, str]] = []

    class UpstreamHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            upstream_seen.append(("GET", self.path))
            body = b'{"data":[{"id":"system.ai.claude-haiku-4-5"}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    mock_srv = LoopbackMockLlmServer(
        ("127.0.0.1", 0),
        default_upstream=f"http://127.0.0.1:{upstream.server_address[1]}",
        state_dir=tmp_path / "mock-state",
        mode="mock",
    )
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()
    try:
        # Control-plane GET is forwarded to upstream
        with urllib.request.urlopen(
            f"{mock_srv.url}/ai-gateway/anthropic/v1/models", timeout=5
        ) as r:
            assert r.status == 200
            assert json.load(r)["data"][0]["id"] == "system.ai.claude-haiku-4-5"
        assert upstream_seen == [("GET", "/ai-gateway/anthropic/v1/models")]

        # Inference POST is served locally by MockLlmEngine (never hits upstream)
        req = urllib.request.Request(
            f"{mock_srv.url}/ai-gateway/anthropic/v1/messages",
            data=json.dumps(
                {
                    "model": "system.ai.claude-haiku-4-5",
                    "stream": False,
                    "messages": [{"role": "user", "content": "say hi in 5 words or less"}],
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
            resp = json.load(r)
            assert resp["content"][0]["text"] == "Hi there!"
        assert len(upstream_seen) == 1
    finally:
        mock_srv.shutdown()
        mock_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_ug_mock_llm_url_leaves_production_url_builders_unchanged(monkeypatch):
    """Zero src/ucode/ edits: URL builders always emit real workspace URLs even with mock active."""
    monkeypatch.setenv("UG_MOCK_LLM_URL", "http://127.0.0.1:41234")
    ws = "https://example.cloud.databricks.com"
    assert build_tool_base_url("claude", ws) == f"{ws}/ai-gateway/anthropic"
    assert build_tool_base_url("codex", ws) == f"{ws}/ai-gateway/codex/v1"
    assert build_tool_base_url("gemini", ws) == f"{ws}/ai-gateway/gemini"
    assert build_copilot_base_url(ws) == f"{ws}/ai-gateway/mlflow/v1"
    assert build_opencode_base_urls(ws)["oss"] == f"{ws}/ai-gateway/mlflow/v1"
    assert build_pi_base_urls(ws)["openai"] == f"{ws}/ai-gateway/codex/v1"


def test_multi_turn_isolation_bedrock_and_antigravity_path():
    engine = MockLlmEngine()
    # Multi-turn: Turn 2 asks for a different file; must NOT replay Turn 1's tool_result
    req = {
        "model": "us.anthropic.claude-opus-5-5",
        "stream": False,
        "tools": [
            {
                "name": "read_file",
                "input_schema": {"type": "object", "properties": {"Path": {"type": "string"}}},
            }
        ],
        "messages": [
            {
                "role": "user",
                "content": "Read the local file /tmp/project with spaces/input-1.txt using a tool.",
            },
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "read_file",
                        "input": {"Path": "/tmp/project with spaces/input-1.txt"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "OLD_VALUE"}],
            },
            {"role": "assistant", "content": [{"type": "text", "text": "OLD_VALUE"}]},
            {
                "role": "user",
                "content": "<system-reminder>You may use the pdf skill when needed.</system-reminder>\nRead the local file /tmp/project with spaces/input-2.txt using a tool. Reply with only its contents.",
            },
        ],
    }
    resp = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(req).encode(),
    )
    body = json.loads(resp.body)
    assert body["model"] == "claude-opus-5-5"
    assert body["content"][0]["type"] == "tool_use"
    assert body["content"][0]["name"] == "read_file"
    assert body["content"][0]["input"] == {"Path": "/tmp/project with spaces/input-2.txt"}


def test_skill_continuation_reads_singular_reference_file():
    engine = MockLlmEngine()
    req = {
        "model": "system.ai.claude-haiku-4-5",
        "stream": False,
        "tools": [
            {
                "name": "Skill",
                "input_schema": {"type": "object", "properties": {"skill": {"type": "string"}}},
            },
            {
                "name": "Read",
                "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}},
            },
        ],
        "messages": [
            {
                "role": "user",
                "content": "Use the fixture-summary skill and reply with only the one-line summary.",
            },
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "s1",
                        "name": "Skill",
                        "input": {"skill": "fixture-summary"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "s1",
                        "content": "Launching skill: fixture-summary",
                    },
                    {
                        "type": "text",
                        "text": "Base directory for this skill: /home/u/.claude/skills/fixture-summary\nRead reference/fixture-facts.md for the token.",
                    },
                ],
            },
        ],
    }
    resp = engine.handle(
        "anthropic_messages", "/ai-gateway/anthropic/v1/messages", {}, json.dumps(req).encode()
    )
    body = json.loads(resp.body)
    assert body["content"][0]["type"] == "tool_use"
    assert body["content"][0]["name"] == "Read"
    assert body["content"][0]["input"] == {
        "file_path": "/home/u/.claude/skills/fixture-summary/reference/fixture-facts.md"
    }


def test_mock_gateway_whitelist_strict_and_network_call_summary(tmp_path, monkeypatch):
    assert (
        classify_endpoint("POST", "/ai-gateway/routing/v1/routes:validate")
        == "smart_routing_validate"
    )
    assert (
        classify_endpoint("POST", "/ai-gateway/routing/v1/routes:select") == "smart_routing_select"
    )
    assert (
        classify_endpoint("GET", "/api/2.1/unity-catalog/model-services?page_size=100")
        == "uc_model_services"
    )

    gw = MockGateway(whitelist={"smart_routing_validate", "smart_routing_select"})
    group, resp = gw.handle(
        "POST",
        "/ai-gateway/routing/v1/routes:select",
        {},
        json.dumps(
            {
                "route_options": [
                    {"model": "system.ai.claude-opus-5-5", "harness": "claude"},
                    {"model": "system.ai.claude-haiku-4-5", "harness": "claude"},
                ]
            }
        ).encode(),
    )
    assert group == "smart_routing_select"
    assert resp is not None
    selected = json.loads(resp.body)["route_selection"][0]["route_option"]["model"]
    assert selected == "system.ai.claude-haiku-4-5"

    # Non-whitelisted group returns None (passthrough)
    group2, resp2 = gw.handle("GET", "/api/2.1/unity-catalog/model-services?page_size=100", {}, b"")
    assert group2 == "uc_model_services"
    assert resp2 is None

    # Verify strict mode + network-calls.jsonl summarizer
    srv = LoopbackMockLlmServer(
        ("127.0.0.1", 0),
        default_upstream="https://demo.cloud.databricks.com",
        state_dir=tmp_path / "job-a",
        mode="mock",
        whitelist={"smart_routing_validate"},
        strict=True,
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(
            f"{srv.url}/ai-gateway/routing/v1/routes:validate",
            data=json.dumps({"route_options": [{"model": "system.ai.claude-haiku-4-5"}]}).encode(),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            assert json.load(r)["is_supported"] is True
        try:
            urllib.request.urlopen(f"{srv.url}/api/2.1/unity-catalog/model-services", timeout=5)
            raise AssertionError("Expected 501 in strict mode")
        except urllib.error.HTTPError as exc:
            assert exc.code == 501
    finally:
        srv.shutdown()
        srv.server_close()

    report = summarize(tmp_path)
    assert "`smart_routing_validate`" in report
    assert "`uc_model_services`" in report


def test_wave2_codex_local_shell_toolsearch_antigravity_and_snapshots(tmp_path):
    engine = MockLlmEngine()
    # 1. Codex 0.156.0 local_shell tool schema
    r_lsh = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-5-6-sol",
                "stream": False,
                "tools": [{"type": "local_shell"}],
                "input": [
                    {
                        "role": "user",
                        "content": "Read the local file input-z99.txt in the current directory using a tool.",
                    }
                ],
            }
        ).encode(),
    )
    out = json.loads(r_lsh.body)["output"]
    assert out[0]["type"] == "local_shell_call"
    assert "input-z99.txt" in " ".join(out[0]["action"]["command"])

    # 2. Cowork ToolSearch deferred MCP -> Turn 2 MCP call
    r_ts = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-haiku-4-5",
                "stream": False,
                "tools": [
                    {
                        "name": "ToolSearch",
                        "input_schema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                        },
                    }
                ],
                "messages": [{"role": "user", "content": "Call mcp__web_search__web_search once."}],
            }
        ).encode(),
    )
    b_ts = json.loads(r_ts.body)["content"]
    assert b_ts[0]["name"] == "ToolSearch"
    assert b_ts[0]["input"] == {"query": "select:mcp__web_search__web_search"}

    # 3. Antigravity resolves relative file path from system workspace directory
    r_agy = engine.handle(
        "gemini_stream",
        "/ai-gateway/gemini/v1beta/models/gemini-4-argon:streamGenerateContent?alt=sse",
        {},
        json.dumps(
            {
                "systemInstruction": {
                    "parts": [
                        {"text": "Workspace: /tmp/ug-integration-project-1/project with spaces"}
                    ]
                },
                "tools": [
                    {
                        "functionDeclarations": [
                            {
                                "name": "read_file",
                                "parameters": {
                                    "type": "object",
                                    "properties": {"Path": {"type": "string"}},
                                },
                            }
                        ]
                    }
                ],
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {
                                "text": "Read the local file input-abc.txt in the current directory using a tool."
                            }
                        ],
                    }
                ],
            }
        ).encode(),
    )
    assert "/tmp/ug-integration-project-1/project with spaces/input-abc.txt" in r_agy.body.decode()

    # 4. SnapshotStore caches GET 200 responses and scrubs emails
    assert redact_text("owner=alice@databricks.com") == "owner=<redacted-email>"
    store = SnapshotStore(capture_path=tmp_path / "captured.json")
    gw = MockGateway(whitelist=set(SNAPSHOT_WHITELIST_GROUPS), snapshots=store)
    _, miss = gw.handle(
        "GET",
        "/ai-gateway/anthropic/v1/models?limit=1000",
        {"authorization": "Bearer tok"},
        b"",
        upstream_host="demo.cloud.databricks.com",
    )
    assert miss is None
    store.put(
        upstream_host="demo.cloud.databricks.com",
        method="GET",
        path_and_query="/ai-gateway/anthropic/v1/models?limit=1000",
        headers={"authorization": "Bearer tok"},
        status_code=200,
        content_type="application/json",
        body=b'{"data":[{"id":"system.ai.claude-haiku-4-5"}],"owner":"alice@databricks.com"}',
    )
    _, hit = gw.handle(
        "GET",
        "/ai-gateway/anthropic/v1/models?limit=1000",
        {"authorization": "Bearer tok"},
        b"",
        upstream_host="demo.cloud.databricks.com",
    )
    assert hit is not None
    # Cache hits replay the exact upstream body; only the evidence file is redacted.
    assert json.loads(hit.body)["owner"] == "alice@databricks.com"

    # 5. routes:select prefers real model ID over bare family alias
    gw_route = MockGateway(whitelist={"smart_routing_select"})
    _, sel_resp = gw_route.handle(
        "POST",
        "/ai-gateway/routing/v1/routes:select",
        {},
        json.dumps(
            {
                "route_options": [
                    {"model": "haiku", "harness": "claude"},
                    {"model": "claude-haiku-5-5", "harness": "claude"},
                ]
            }
        ).encode(),
    )
    assert sel_resp is not None
    assert (
        json.loads(sel_resp.body)["route_selection"][0]["route_option"]["model"]
        == "claude-haiku-5-5"
    )

    # 6. SnapshotStore isolates credentials via auth fingerprint and ignores invalid tokens
    store_auth = SnapshotStore()
    gw_auth = MockGateway(whitelist=set(SNAPSHOT_WHITELIST_GROUPS), snapshots=store_auth)
    store_auth.put(
        upstream_host="demo.cloud.databricks.com",
        method="GET",
        path_and_query="/api/2.1/unity-catalog/model-services?page_size=50",
        headers={"authorization": "Bearer valid-tok"},
        status_code=200,
        content_type="application/json",
        body=b'{"model_services":[]}',
    )
    _, hit_valid = gw_auth.handle(
        "GET",
        "/api/2.1/unity-catalog/model-services?page_size=50",
        {"authorization": "Bearer valid-tok"},
        b"",
        upstream_host="demo.cloud.databricks.com",
    )
    _, miss_bad = gw_auth.handle(
        "GET",
        "/api/2.1/unity-catalog/model-services?page_size=50",
        {"authorization": "Bearer bad-tok"},
        b"",
        upstream_host="demo.cloud.databricks.com",
    )
    assert hit_valid is not None
    assert miss_bad is None

    # 7. Cowork Windows drive-absolute folder prioritized over POSIX /sessions/ mount
    r_cowork_win = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-haiku-4-5",
                "stream": False,
                "system": r"Working folder: C:\Users\runneradmin\Documents\CoworkProbe and VM mount /sessions/abc/mnt/CoworkProbe",
                "tools": [
                    {
                        "name": "Read",
                        "input_schema": {
                            "type": "object",
                            "properties": {"file_path": {"type": "string"}},
                        },
                    }
                ],
                "messages": [
                    {
                        "role": "user",
                        "content": "Use the Read tool to read input.txt in the selected local folder.",
                    }
                ],
            }
        ).encode(),
    )
    assert (
        json.loads(r_cowork_win.body)["content"][0]["input"]["file_path"]
        == r"C:\Users\runneradmin\Documents\CoworkProbe\input.txt"
    )

    # 8. Cowork MCP prefers www.databricks.com / databricks.com over docs.databricks.com
    r_mcp_url = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-haiku-4-5",
                "stream": False,
                "tools": [
                    {
                        "name": "mcp__web_search__web_search",
                        "input_schema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                        },
                    }
                ],
                "messages": [
                    {
                        "role": "user",
                        "content": "Pick one search result whose URL has host databricks.com or www.databricks.com.",
                    },
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "w1",
                                "name": "mcp__web_search__web_search",
                                "input": {"query": "Databricks"},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "w1",
                                "content": "1. https://docs.databricks.com/aws/en/ 2. https://www.databricks.com/product/unity-catalog",
                            }
                        ],
                    },
                ],
            }
        ).encode(),
    )
    assert (
        json.loads(r_mcp_url.body)["content"][0]["text"]
        == "https://www.databricks.com/product/unity-catalog"
    )

    # 9. Codex Desktop skill MCP chain (read task.md -> web_search -> completion token)
    r_cd_mcp = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-5-6-sol",
                "stream": False,
                "tools": [
                    {
                        "type": "function",
                        "name": "mcp__system-ai-web_search__web_search",
                        "parameters": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                        },
                    }
                ],
                "input": [
                    {"role": "user", "content": "Use $ug-desktop-search."},
                    {
                        "type": "function_call",
                        "call_id": "c1",
                        "name": "exec_command",
                        "arguments": '{"cmd":"cat references/task.md"}',
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "c1",
                        "output": "Query: databricks docs 999\nCompletion token: tok-abc-999\n",
                    },
                ],
            }
        ).encode(),
    )
    cd_out = json.loads(r_cd_mcp.body)["output"]
    assert cd_out[0]["name"] == "mcp__system-ai-web_search__web_search"
    assert json.loads(cd_out[0]["arguments"]) == {"query": "databricks docs 999"}


def test_wave4_desktop_alias_decode_macos_host_path_copilot_name_and_codex_multi_user():
    engine = MockLlmEngine()
    # 1. Decode numeric desktop model alias (system.ai.glm-5-3-flash)
    encoded = "anthropic-aigw-115121115116101109.097105.103108109045053045051045102108097115104"
    r_alias = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": encoded,
                "stream": False,
                "messages": [{"role": "user", "content": "say hi"}],
            }
        ).encode(),
    )
    assert json.loads(r_alias.body)["model"] == "system.ai.glm-5-3-flash"

    # 2. macOS Cowork prefers /Users/.../CoworkProbe over /sessions/.../mnt/CoworkProbe
    r_mac = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-haiku-4-5",
                "stream": False,
                "system": "VM mount /sessions/abc/mnt/CoworkProbe, host path /Users/runner/Documents/CoworkProbe",
                "tools": [
                    {
                        "name": "Read",
                        "input_schema": {
                            "type": "object",
                            "properties": {"file_path": {"type": "string"}},
                        },
                    }
                ],
                "messages": [
                    {
                        "role": "user",
                        "content": "Use the Read tool to read input.txt in the selected local folder.",
                    }
                ],
            }
        ).encode(),
    )
    assert (
        json.loads(r_mac.body)["content"][0]["input"]["file_path"]
        == "/Users/runner/Documents/CoworkProbe/input.txt"
    )

    # 3. Copilot task tool receives BOTH description and name
    r_cop = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-haiku-4-5",
                "stream": False,
                "tools": [
                    {
                        "name": "task",
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "prompt": {"type": "string"},
                                "description": {"type": "string"},
                                "name": {"type": "string"},
                                "agent_type": {"type": "string"},
                            },
                        },
                    }
                ],
                "messages": [
                    {
                        "role": "user",
                        "content": "Call the task tool twice in parallel, with agent_type explore: folder north and folder south.",
                    }
                ],
            }
        ).encode(),
    )
    blocks = json.loads(r_cop.body)["content"]
    assert len(blocks) == 2
    assert blocks[0]["input"]["name"] == "explore-1"
    assert blocks[0]["input"]["description"] == "explore-1"

    # 4. Codex consecutive user items (prompt + <skill> + hook context) preserve real prompt
    r_codex = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-6-1-sol",
                "stream": False,
                "tools": [
                    {
                        "type": "function",
                        "name": "exec_command",
                        "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
                    }
                ],
                "input": [
                    {
                        "role": "user",
                        "content": "Read the local file input-810e.txt in the current directory using a tool.",
                    },
                    {
                        "role": "user",
                        "content": "Smart Router Orchestrator context: delegate when helpful.",
                    },
                ],
            }
        ).encode(),
    )
    out = json.loads(r_codex.body)["output"]
    assert out[0]["type"] == "function_call"
    assert out[0]["name"] == "exec_command"
    assert "input-810e.txt" in out[0]["arguments"]


def test_wave5_codex_responses_lite_and_inlined_skill_reference():
    engine = MockLlmEngine()
    # 1. Codex responses-lite omits `tools` on the wire for GPT-5.6/6.1 Sol
    r_lite = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {"x-openai-internal-codex-responses-lite": "1"},
        json.dumps(
            {
                "model": "system.ai.gpt-5-6-sol",
                "stream": False,
                "tool_choice": "auto",
                "input": [
                    {
                        "role": "user",
                        "content": "Read the local file input-sol99.txt in the current directory using a tool.",
                    }
                ],
            }
        ).encode(),
    )
    out_lite = json.loads(r_lite.body)["output"]
    assert out_lite[0]["type"] == "function_call"
    assert out_lite[0]["name"] == "exec_command"
    assert "input-sol99.txt" in out_lite[0]["arguments"]

    # 2. Codex responses-lite with inlined <skill> reads reference/fixture-facts.md directly (not SKILL.md)
    r_skill = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {"x-openai-internal-codex-responses-lite": "1"},
        json.dumps(
            {
                "model": "system.ai.gpt-5-6-sol",
                "stream": False,
                "tool_choice": "auto",
                "input": [
                    {
                        "role": "user",
                        "content": "Use $fixture-summary and reply with only the one-line summary.",
                    },
                    {
                        "role": "user",
                        "content": "<skill>\n<name>fixture-summary</name>\n<path>/tmp/u/.agents/skills/fixture-summary/SKILL.md</path>\nRead reference/fixture-facts.md for the token.\n</skill>",
                    },
                ],
            }
        ).encode(),
    )
    out_skill = json.loads(r_skill.body)["output"]
    assert out_skill[0]["name"] == "exec_command"
    assert (
        "/tmp/u/.agents/skills/fixture-summary/reference/fixture-facts.md"
        in out_skill[0]["arguments"]
    )


def test_wave6_safeguard_results_collaboration_namespace_and_code_mode_exec():
    engine = MockLlmEngine()
    # 1. Anthropic server-side safeguard_results attached when `safeguards` is in request
    r_sg = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {"anthropic-beta": "dangerous-tool-use-2026-09-03"},
        json.dumps(
            {
                "model": "system.ai.claude-sonnet-5-5",
                "stream": True,
                "safeguards": {"dangerous_tool_use": {}},
                "tools": [
                    {
                        "name": "Read",
                        "input_schema": {
                            "type": "object",
                            "properties": {"file_path": {"type": "string"}},
                        },
                    }
                ],
                "messages": [
                    {
                        "role": "user",
                        "content": "Read the local file input-sg1.txt using a tool. Reply with only its contents.",
                    }
                ],
            }
        ).encode(),
    )
    sg_text = r_sg.body.decode()
    assert '"safeguard_results"' in sg_text
    assert '"dangerous_tool_use"' in sg_text
    assert '"not_flagged"' in sg_text

    # 2. Codex responses-lite additional_tools -> collaboration namespace on spawn_agent
    r_collab = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {"x-openai-internal-codex-responses-lite": "1"},
        json.dumps(
            {
                "model": "system.ai.gpt-6-1-sol",
                "stream": False,
                "tool_choice": "auto",
                "input": [
                    {
                        "type": "additional_tools",
                        "role": "developer",
                        "tools": [
                            {
                                "type": "namespace",
                                "name": "collaboration",
                                "tools": [
                                    {
                                        "type": "function",
                                        "name": "spawn_agent",
                                        "parameters": {
                                            "type": "object",
                                            "properties": {"message": {"type": "string"}},
                                        },
                                    },
                                    {
                                        "type": "function",
                                        "name": "wait_agent",
                                        "parameters": {
                                            "type": "object",
                                            "properties": {"ids": {"type": "array"}},
                                        },
                                    },
                                ],
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": "Delegate this task to one subagent: read the local file input-c4.txt using a tool. Do not read the file yourself.",
                    },
                ],
            }
        ).encode(),
    )
    out_collab = json.loads(r_collab.body)["output"]
    assert out_collab[0]["type"] == "function_call"
    assert out_collab[0]["name"] == "spawn_agent"
    assert out_collab[0]["namespace"] == "collaboration"

    # 3. Codex Desktop Code-Mode custom_tool_call `exec` invokes MCP web_search via JS tools object
    r_exec = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {"x-openai-internal-codex-responses-lite": "1"},
        json.dumps(
            {
                "model": "system.ai.gpt-5-6-sol",
                "stream": True,
                "tool_choice": "auto",
                "input": [
                    {
                        "type": "additional_tools",
                        "role": "developer",
                        "tools": [
                            {
                                "type": "namespace",
                                "name": "functions",
                                "tools": [{"type": "custom", "name": "exec", "description": "JS"}],
                            }
                        ],
                    },
                    {"role": "user", "content": "Use $ug-desktop-search."},
                    {
                        "type": "function_call",
                        "call_id": "c1",
                        "name": "exec_command",
                        "arguments": '{"cmd":"cat references/task.md"}',
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "c1",
                        "output": "Query: Databricks Unity Catalog 777\nCompletion token: tok-777\n",
                    },
                ],
            }
        ).encode(),
    )
    exec_sse = r_exec.body.decode()
    assert "response.custom_tool_call_input.delta" in exec_sse
    assert "mcp__system_ai_web_search__web_search" in exec_sse
    assert "Databricks Unity Catalog 777" in exec_sse


def test_wave7_async_subagent_handback_and_clean_file_output():
    engine = MockLlmEngine()
    # 1. Trailing blank line numbers are stripped cleanly from Read results
    r_read = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-haiku-4-5",
                "stream": False,
                "messages": [
                    {"role": "user", "content": "Read input-a.txt using a tool."},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "t1",
                                "name": "Read",
                                "input": {"file_path": "input-a.txt"},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "t1",
                                "content": "     1→7d8acf\n     2→\n",
                            }
                        ],
                    },
                ],
            }
        ).encode(),
    )
    assert json.loads(r_read.body)["content"][0]["text"] == "7d8acf"

    # 2. Async Agent launch waits cleanly instead of echoing internal metadata
    r_wait = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-sonnet-5-5",
                "stream": False,
                "messages": [
                    {"role": "user", "content": "Delegate to one subagent."},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "a1",
                                "name": "Agent",
                                "input": {"prompt": "read"},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "a1",
                                "content": "Async agent launched successfully. (This tool result is internal metadata)",
                            }
                        ],
                    },
                ],
            }
        ).encode(),
    )
    assert "Async agent launched" not in json.loads(r_wait.body)["content"][0]["text"]

    # 3. <agent-message> handback inside <system-reminder> returns child's exact answer
    r_handback = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-sonnet-5-5",
                "stream": False,
                "messages": [
                    {"role": "user", "content": "Delegate to one subagent."},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "a1",
                                "name": "Agent",
                                "input": {"prompt": "read"},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "a1",
                                "content": "Async agent launched successfully.",
                            }
                        ],
                    },
                    {"role": "assistant", "content": [{"type": "text", "text": "Waiting."}]},
                    {
                        "role": "user",
                        "content": '<system-reminder>\n<agent-message from="abc">\n[Subagent hand-back] The report follows:\n  8577b8\n</agent-message>\n</system-reminder>',
                    },
                ],
            }
        ).encode(),
    )
    assert json.loads(r_handback.body)["content"][0]["text"] == "8577b8"

    # 4. Codex 0.171.0 Code-Mode spawn_agent inside `exec` + $smart-router toggle + Reply with only
    r_cm_spawn = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {"x-openai-internal-codex-responses-lite": "1"},
        json.dumps(
            {
                "model": "system.ai.gpt-6-sol",
                "stream": False,
                "tool_choice": "auto",
                "input": [
                    {
                        "type": "additional_tools",
                        "role": "developer",
                        "tools": [
                            {
                                "type": "namespace",
                                "name": "functions",
                                "tools": [
                                    {"type": "custom", "name": "exec", "description": "JS"},
                                    {
                                        "type": "function",
                                        "name": "exec_command",
                                        "parameters": {
                                            "type": "object",
                                            "properties": {"cmd": {"type": "string"}},
                                        },
                                    },
                                ],
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": 'Please spawn exactly one subagent with task name "ug_f5214d" to calculate 1+1. Tell the subagent to reply exactly "ug_f5214d=<n>". Do not calculate it yourself.',
                    },
                ],
            }
        ).encode(),
    )
    out_cm = json.loads(r_cm_spawn.body)["output"]
    assert out_cm[0]["type"] == "custom_tool_call"
    assert out_cm[0]["name"] == "exec"
    assert "findTool(tools, 'spawn_agent')" in out_cm[0]["input"]
    assert "findTool(tools, 'wait_agent')" in out_cm[0]["input"]

    # 4b. Codex <subagent_notification> + literal ug_f5214d=2 child reply
    r_sub_notif = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-6-sol",
                "stream": False,
                "input": [
                    {
                        "role": "user",
                        "content": '<subagent_notification>{"agent_id":"a1","status":{"completed":"ug_f5214d=2"}}</subagent_notification>',
                    }
                ],
            }
        ).encode(),
    )
    assert "ug_f5214d=2" in r_sub_notif.body.decode()

    r_lit_child = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-6-sol",
                "stream": False,
                "input": [
                    {"role": "user", "content": 'Calculate 1+1 and reply exactly "ug_f5214d=2".'}
                ],
            }
        ).encode(),
    )
    assert "ug_f5214d=2" in r_lit_child.body.decode()

    r_sr_off = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {"x-openai-internal-codex-responses-lite": "1"},
        json.dumps(
            {
                "model": "system.ai.gpt-6-sol",
                "stream": False,
                "tool_choice": "auto",
                "input": [
                    {
                        "type": "additional_tools",
                        "role": "developer",
                        "tools": [
                            {
                                "type": "namespace",
                                "name": "functions",
                                "tools": [
                                    {
                                        "type": "function",
                                        "name": "exec_command",
                                        "parameters": {
                                            "type": "object",
                                            "properties": {"cmd": {"type": "string"}},
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {"role": "user", "content": "Use $smart-router to turn routing off."},
                ],
            }
        ).encode(),
    )
    assert "--disable-smart-routing" in json.loads(r_sr_off.body)["output"][0]["arguments"]

    r_only = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {"x-openai-internal-codex-responses-lite": "1"},
        json.dumps(
            {
                "model": "system.ai.gpt-6-sol",
                "stream": False,
                "input": [{"role": "user", "content": "Reply with only mk_abc123. Use no tools."}],
            }
        ).encode(),
    )
    assert r_only.body and "mk_abc123" in r_only.body.decode()

    # 5. Claude 2.1.290 SubagentHandback wrapping + all-digit file content preservation
    r_hb_call = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-haiku-5-5",
                "stream": False,
                "tools": [
                    {
                        "name": "SubagentHandback",
                        "input_schema": {
                            "type": "object",
                            "properties": {"report": {"type": "string"}},
                        },
                    }
                ],
                "messages": [
                    {"role": "user", "content": "Read input-digits.txt using a tool."},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "r1",
                                "name": "Read",
                                "input": {"file_path": "input-digits.txt"},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "r1",
                                "content": "     1→482130\n     2→\n",
                            }
                        ],
                    },
                ],
            }
        ).encode(),
    )
    hb_content = json.loads(r_hb_call.body)["content"]
    assert hb_content[0]["type"] == "tool_use"
    assert hb_content[0]["name"] == "SubagentHandback"
    assert hb_content[0]["input"] == {"report": "482130"}

    r_hb_done = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-haiku-5-5",
                "stream": False,
                "tools": [
                    {
                        "name": "SubagentHandback",
                        "input_schema": {
                            "type": "object",
                            "properties": {"report": {"type": "string"}},
                        },
                    }
                ],
                "messages": [
                    {"role": "user", "content": "Read input-digits.txt using a tool."},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "hb1",
                                "name": "SubagentHandback",
                                "input": {"report": "482130"},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "hb1",
                                "content": "Report delivered.",
                            }
                        ],
                    },
                ],
            }
        ).encode(),
    )
    assert json.loads(r_hb_done.body)["content"][0]["text"] == "482130"


def test_declarative_per_test_script_and_rules_api(tmp_path):
    """Tests can drive turns declaratively via MockLlmClient without touching engine heuristics."""
    srv = LoopbackMockLlmServer(
        ("127.0.0.1", 0),
        default_upstream="https://dbc-declarative.cloud.databricks.com",
        state_dir=tmp_path / "decl",
        mode="mock",
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        client = MockLlmClient(srv.url)
        # Strict declarative mode: disable default heuristics completely!
        client.reset(use_defaults=False)

        # Register an ordered 2-turn script (tool call -> reply from tool result)
        client.script(
            when(name="read_secret", user_regex=r"inspect\s+(\S+)").call_tool(
                "Read", {"file_path": "{group_1}"}
            ),
            when(name="return_secret", tool_result_from="Read").reply_from_tool_result(),
        )
        # Also register a reusable predicate rule for a greeting
        client.when(name="custom_ping", user_contains="ping-custom").reply("PONG-CUSTOM")

        with httpx.Client(trust_env=False) as http:
            # Turn 1: matches script step 1 with regex capture interpolation!
            r1 = http.post(
                f"{srv.url}/ai-gateway/anthropic/v1/messages",
                json={
                    "model": "system.ai.claude-sonnet-5-5",
                    "stream": False,
                    "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
                    "messages": [{"role": "user", "content": "Please inspect notes-42.txt now"}],
                },
            )
            assert r1.status_code == 200
            c1 = r1.json()["content"][0]
            assert c1["type"] == "tool_use"
            assert c1["name"] == "Read"
            assert c1["input"] == {"file_path": "notes-42.txt"}

            # Turn 2: matches script step 2 -> returns cleaned tool result!
            r2 = http.post(
                f"{srv.url}/ai-gateway/anthropic/v1/messages",
                json={
                    "model": "system.ai.claude-sonnet-5-5",
                    "stream": False,
                    "messages": [
                        {"role": "user", "content": "Please inspect notes-42.txt now"},
                        {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "t1",
                                    "name": "Read",
                                    "input": {"file_path": "notes-42.txt"},
                                }
                            ],
                        },
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "t1",
                                    "content": "     1\tSECRET_VAL_42\n     2\t",
                                }
                            ],
                        },
                    ],
                },
            )
            assert r2.status_code == 200
            assert r2.json()["content"][0]["text"] == "SECRET_VAL_42"

            # Turn 3: matches reusable declarative rule
            r3 = http.post(
                f"{srv.url}/ai-gateway/anthropic/v1/messages",
                json={
                    "model": "system.ai.claude-haiku-5-5",
                    "stream": False,
                    "messages": [{"role": "user", "content": "Say ping-custom"}],
                },
            )
            assert r3.json()["content"][0]["text"] == "PONG-CUSTOM"

            # Turn 4: unmatched turn in use_defaults=False mode returns explicit strict marker
            r4 = http.post(
                f"{srv.url}/ai-gateway/anthropic/v1/messages",
                json={
                    "model": "system.ai.claude-haiku-5-5",
                    "stream": False,
                    "messages": [{"role": "user", "content": "Unscripted turn"}],
                },
            )
            assert "no mock rule or script matched" in r4.json()["content"][0]["text"]

        # Reset clears per-test rules cleanly
        client.reset(use_defaults=True)
        assert client.state()["rules_count"] == 0
        assert client.state()["script_queue_len"] == 0
    finally:
        srv.shutdown()
        srv.server_close()


def test_https_proxy_intercepts_databricks_and_blocks_external_hosts(tmp_path):
    """Verify transparent HTTPS_PROXY interception over ephemeral CA and 403 blocking of external hosts."""
    srv = LoopbackMockLlmServer(
        ("127.0.0.1", 0),
        default_upstream="https://dbc-proxy-test.cloud.databricks.com",
        state_dir=tmp_path / "proxy",
        mode="mock",
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert srv.tls is not None
        ca_bundle = str(srv.tls.ca_bundle_path)
        client = MockLlmClient(srv.url)
        ws = "https://dbc-proxy-test.cloud.databricks.com"
        ssl_ctx = ssl.create_default_context(cafile=ca_bundle)
        with httpx.Client(proxy=srv.url, verify=ssl_ctx, trust_env=False) as http:
            # 1. External non-Databricks hosts are blocked with HTTP 403
            with pytest.raises(httpx.ProxyError):
                http.get("https://example.com/")
            r_http_ext = http.get("http://example.com/test")
            assert r_http_ext.status_code == 403
            assert r_http_ext.json()["error"] == "outbound_network_blocked"
            assert any(b["host"] == "example.com" for b in client.blocked_outbound_calls())

            # 2. Real Databricks HTTPS URLs are transparently intercepted over ephemeral TLS
            r_oidc = http.get(f"{ws}/oidc/.well-known/oauth-authorization-server")
            assert r_oidc.status_code == 200
            assert r_oidc.json()["issuer"] == f"{ws}/oidc"
            assert r_oidc.json()["token_endpoint"] == f"{ws}/oidc/v1/token"

            r_llm = http.post(
                f"{ws}/ai-gateway/anthropic/v1/messages",
                json={
                    "model": "system.ai.claude-haiku-5-5",
                    "stream": False,
                    "messages": [{"role": "user", "content": "say hi"}],
                },
            )
            assert r_llm.status_code == 200
            assert r_llm.json()["content"][0]["text"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_install_venv_sitecustomize_refuses_non_disposable_path(tmp_path, monkeypatch):
    """Verify install_venv_sitecustomize refuses non-temp paths outside GITHUB_ACTIONS."""
    import subprocess as sp

    from scripts.mock_llm.start_loopback import install_venv_sitecustomize

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "proxy-env.json").write_text(
        json.dumps({"HTTPS_PROXY": "http://127.0.0.1:12345"}), encoding="utf-8"
    )
    non_temp_dir = tmp_path / "fake-home-site-packages"
    non_temp_dir.mkdir()

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(
        "scripts.mock_llm.start_loopback._is_disposable_path",
        lambda _p: False,
    )
    monkeypatch.setattr(sp, "check_output", lambda *a, **kw: str(non_temp_dir))
    with pytest.raises(RuntimeError, match="Refusing to install sitecustomize.py"):
        install_venv_sitecustomize("/usr/bin/python3", state_dir)

    # Explicitly allowed with allow_non_temp=True
    installed = install_venv_sitecustomize("/usr/bin/python3", state_dir, allow_non_temp=True)
    assert installed == non_temp_dir / "sitecustomize.py"
    assert installed.is_file()


def test_start_loopback_retries_windows_permission_error_and_lazy_tls(tmp_path, monkeypatch):
    """Verify Windows ready.json PermissionError retry and lazy ephemeral TLS initialization."""
    from pathlib import Path

    from scripts.mock_llm.start_loopback import _wait_for_ready_file

    # 1. LoopbackMockLlmServer does not eagerly spawn openssl/CA keygen until `.tls` is accessed
    srv = LoopbackMockLlmServer(
        ("127.0.0.1", 0),
        default_upstream="https://demo.cloud.databricks.com",
        state_dir=tmp_path / "lazy",
        mode="mock",
    )
    try:
        assert srv._tls is None
        assert not (tmp_path / "lazy" / "ephemeral-ca.pem").exists()
        assert srv.tls is not None
        assert (tmp_path / "lazy" / "ephemeral-ca.pem").is_file()
    finally:
        srv.server_close()

    # 2. _wait_for_ready_file retries transient PermissionError & partial JSON reads on Windows
    ready_path = tmp_path / "ready.json"
    log_path = tmp_path / "mock-llm.log"
    ready_path.write_text(json.dumps({"url": "http://127.0.0.1:43210"}), encoding="utf-8")

    orig_read_text = Path.read_text
    attempts = {"count": 0}

    def flaky_read_text(self: Path, *args, **kwargs):
        if self == ready_path:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise PermissionError(13, "Permission denied", str(self))
            if attempts["count"] == 2:
                return "{partial"
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    parsed = _wait_for_ready_file(ready_path, log_path, timeout=5.0)
    assert parsed["url"] == "http://127.0.0.1:43210"
    assert attempts["count"] == 3


def test_cuj3_deferred_mcp_toolsearch_and_call():
    engine = MockLlmEngine()
    prompt = (
        "Use these read-only MCP tools: call describe_fixture on ug_e2e-tools-fixture_metadata "
        "with run_id=d5b51b6ffeec; call read_fixture on ug_e2e-tools-fixture_reader "
        "with run_id=d5b51b6ffeec. Do not use shell commands, files, or subagents. "
        "After both tools succeed, reply with only: complete d5b51b6ffeec"
    )
    # Turn 1: tools deferred behind ToolSearch -> selects both exact deferred MCP tools
    r1 = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "ug_e2e.models.claude_sonnet",
                "stream": False,
                "system": (
                    "Available deferred tools:\n"
                    "mcp__ug_e2e-tools-fixture_metadata__describe_fixture\n"
                    "mcp__ug_e2e-tools-fixture_reader__read_fixture"
                ),
                "tools": [
                    {
                        "name": "ToolSearch",
                        "input_schema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                        },
                    }
                ],
                "messages": [{"role": "user", "content": prompt}],
            }
        ).encode(),
    )
    c1 = json.loads(r1.body)["content"][0]
    assert c1["type"] == "tool_use"
    assert c1["name"] == "ToolSearch"
    assert (
        c1["input"]["query"]
        == "select:mcp__ug_e2e-tools-fixture_metadata__describe_fixture,mcp__ug_e2e-tools-fixture_reader__read_fixture"
    )

    # Turn 2: after ToolSearch loads both tools -> invokes both MCP tools before mcp_complete_receipt
    r2 = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "ug_e2e.models.claude_sonnet",
                "stream": False,
                "tools": [
                    {
                        "name": "ToolSearch",
                        "input_schema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                        },
                    },
                    {
                        "name": "mcp__ug_e2e-tools-fixture_metadata__describe_fixture",
                        "input_schema": {
                            "type": "object",
                            "properties": {"run_id": {"type": "string"}},
                        },
                    },
                    {
                        "name": "mcp__ug_e2e-tools-fixture_reader__read_fixture",
                        "input_schema": {
                            "type": "object",
                            "properties": {"run_id": {"type": "string"}},
                        },
                    },
                ],
                "messages": [
                    {"role": "user", "content": prompt},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_1",
                                "name": "ToolSearch",
                                "input": {"query": c1["input"]["query"]},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "tu_1", "content": "loaded"}
                        ],
                    },
                ],
            }
        ).encode(),
    )
    uses = [b for b in json.loads(r2.body)["content"] if b["type"] == "tool_use"]
    assert {u["name"] for u in uses} == {
        "mcp__ug_e2e-tools-fixture_metadata__describe_fixture",
        "mcp__ug_e2e-tools-fixture_reader__read_fixture",
    }
    assert all(u["input"]["run_id"] == "d5b51b6ffeec" for u in uses)


def test_codex_smart_router_usage_action_and_fenced_report():
    engine = MockLlmEngine()
    # Turn 1: `$smart-router usage` invokes `ug_smart_router` with `action="usage"`
    r1 = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-6-sol",
                "stream": False,
                "tools": [
                    {
                        "type": "function",
                        "name": "ug_smart_router",
                        "parameters": {
                            "type": "object",
                            "properties": {"action": {"type": "string"}},
                        },
                    }
                ],
                "input": [{"role": "user", "content": "$smart-router usage"}],
            }
        ).encode(),
    )
    out1 = json.loads(r1.body)["output"][0]
    assert out1["type"] == "function_call"
    assert out1["name"] == "ug_smart_router"
    assert json.loads(out1["arguments"]) == {"action": "usage"}

    # Turn 2: tool result containing JSON `report` is echoed verbatim inside ```text fences
    report_text = "Actual estimated cost: $0.0012\nBaseline estimated cost: $0.0024"
    r2 = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-6-sol",
                "stream": False,
                "input": [
                    {"role": "user", "content": "$smart-router usage"},
                    {
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "ug_smart_router",
                        "arguments": json.dumps({"action": "usage"}),
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call_1",
                        "output": json.dumps({"ok": True, "report": report_text}),
                    },
                ],
            }
        ).encode(),
    )
    msg_text = json.loads(r2.body)["output"][0]["content"][0]["text"]
    assert msg_text == f"```text\n{report_text}\n```"

    # Turn 2b: double-encoded JSON from Code Mode `exec` `JSON.stringify(...)` also unwraps cleanly
    r2b = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-6-sol",
                "stream": False,
                "input": [
                    {"role": "user", "content": "$smart-router usage"},
                    {
                        "type": "custom_tool_call",
                        "call_id": "call_2",
                        "name": "exec",
                        "input": "text(JSON.stringify(await fn({action: 'usage'})))",
                    },
                    {
                        "type": "custom_tool_call_output",
                        "call_id": "call_2",
                        "output": json.dumps(json.dumps({"report": report_text})),
                    },
                ],
            }
        ).encode(),
    )
    assert json.loads(r2b.body)["output"][0]["content"][0]["text"] == f"```text\n{report_text}\n```"

    # Turn 3: `router-policies-v1` honors explicit subagent model request in `routes:select`
    gw = MockGateway()
    _grp, resp = gw.handle(
        "POST",
        "/ai-gateway/routing/v1/routes:select",
        {},
        json.dumps(
            {
                "route_options": [
                    {"model": "system.ai.claude-haiku-4-5"},
                    {"model": "system.ai.claude-sonnet-4-6"},
                ],
                "route_selector": {
                    "config": {
                        "smart_router": {
                            "policy_version": "router-policies-v1",
                            "latest_user_instruction": "pls spawn a sonnet subagent to run 1+1",
                        }
                    }
                },
            }
        ).encode(),
    )
    assert resp is not None
    sel = json.loads(resp.body)
    assert sel["route_selection"][0]["route_option"]["model"] == "system.ai.claude-sonnet-4-6"
    assert "because the current user explicitly requested this eligible model" in sel["rationale"]


@pytest.mark.parametrize(
    ("prompt", "expected_model"),
    [
        ("pls spawn a sonnet subagent to run 1+1", "sonnet"),
        ("pls spawn a subagent to run 1+1", None),
    ],
)
def test_claude_spawn_names_requested_model_only_when_prompt_names_one(prompt, expected_model):
    engine = MockLlmEngine()
    resp = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-sonnet-4-6",
                "stream": False,
                "tools": [
                    {
                        "name": "Agent",
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "prompt": {"type": "string"},
                                "description": {"type": "string"},
                                "subagent_type": {"type": "string"},
                                "model": {"type": "string"},
                            },
                        },
                    }
                ],
                "messages": [{"role": "user", "content": prompt}],
            }
        ).encode(),
    )
    uses = [b for b in json.loads(resp.body)["content"] if b["type"] == "tool_use"]
    assert len(uses) == 1 and uses[0]["name"] == "Agent"
    assert uses[0]["input"].get("model") == expected_model
    assert "1+1" in uses[0]["input"]["prompt"]


def test_codex_code_mode_spawn_names_requested_model():
    engine = MockLlmEngine()
    resp = engine.handle(
        "openai_responses",
        "/ai-gateway/codex/v1/responses",
        {},
        json.dumps(
            {
                "model": "system.ai.gpt-6-sol",
                "stream": False,
                "input": [
                    {
                        "type": "additional_tools",
                        "role": "developer",
                        "tools": [
                            {
                                "type": "namespace",
                                "name": "functions",
                                "tools": [{"type": "custom", "name": "exec", "description": "JS"}],
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": "pls spawn a system.ai.gpt-6-luna subagent to run 1+1",
                    },
                ],
            }
        ).encode(),
    )
    calls = [o for o in json.loads(resp.body)["output"] if o["type"] == "custom_tool_call"]
    assert len(calls) == 1
    assert '"model": "system.ai.gpt-6-luna"' in calls[0]["input"]


def test_snapshot_store_write_invalidates_cached_reads_for_host():
    store = SnapshotStore()
    hdrs = {"authorization": "Bearer token-a"}
    for host in ("dbc-a.cloud.databricks.com", "dbc-b.cloud.databricks.com"):
        store.put(
            upstream_host=host,
            method="GET",
            path_and_query="/api/ai-gateway/v2/coding-agent-configs",
            headers=hdrs,
            status_code=200,
            content_type="application/json",
            body=b'{"coding_agent_configs": []}',
        )
    path = "/api/ai-gateway/v2/coding-agent-configs"
    assert store.get("dbc-a.cloud.databricks.com", "GET", path, hdrs) is not None
    assert store.invalidate_host("DBC-A.cloud.databricks.com") == 1
    assert store.get("dbc-a.cloud.databricks.com", "GET", path, hdrs) is None
    assert store.get("dbc-b.cloud.databricks.com", "GET", path, hdrs) is not None


def test_named_spawn_child_prompt_is_answered_with_the_number():
    engine = MockLlmEngine()
    parent = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-sonnet-4-6",
                "stream": False,
                "tools": [
                    {
                        "name": "Agent",
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "prompt": {"type": "string"},
                                "model": {"type": "string"},
                            },
                        },
                    }
                ],
                "messages": [
                    {
                        "role": "user",
                        "content": 'pls spawn a sonnet subagent to run 1+1 Use the Agent tool with subagent_type "general-purpose"; do not fork or resume.',
                    }
                ],
            }
        ).encode(),
    )
    spawn = next(b for b in json.loads(parent.body)["content"] if b["type"] == "tool_use")
    assert spawn["input"]["prompt"] == "Calculate 1+1 and reply with only the number."
    child = engine.handle(
        "anthropic_messages",
        "/ai-gateway/anthropic/v1/messages",
        {},
        json.dumps(
            {
                "model": "system.ai.claude-sonnet-4-6",
                "stream": False,
                "messages": [{"role": "user", "content": spawn["input"]["prompt"]}],
            }
        ).encode(),
    )
    texts = [b["text"] for b in json.loads(child.body)["content"] if b["type"] == "text"]
    assert texts == ["2"]


def test_snapshot_store_serves_exact_body_but_redacts_evidence(tmp_path):
    capture = tmp_path / "captured-snapshots.json"
    store = SnapshotStore(capture_path=capture)
    hdrs = {"authorization": "Bearer token-a"}
    path = "/api/ai-gateway/v2/coding-agent-configs"
    body = {"overrides": [{"principals": ["ug-e2e-phantom@example.com"]}]}
    store.put(
        upstream_host="dbc-a.cloud.databricks.com",
        method="GET",
        path_and_query=path,
        headers=hdrs,
        status_code=200,
        content_type="application/json",
        body=json.dumps(body).encode(),
    )
    served = store.get("dbc-a.cloud.databricks.com", "GET", path, hdrs)
    assert served is not None and json.loads(served.body) == body
    assert "ug-e2e-phantom@example.com" not in capture.read_text(encoding="utf-8")
