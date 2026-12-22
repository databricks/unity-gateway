"""Exercise the generated Cowork display module in the real native extension host."""

import html
import json
import os
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

from session import Session, install_header_mod

from tests.native_claude.messages_api import messages_api
from ucode import claude_answer_delivery
from ucode.agents.claude import _enable_header_mod
from ucode.agents.desktop import claude as desktop
from ucode.agents.desktop import cowork_routing
from ucode.smart_routing import orchestrator, pricing, savings


def _hook_contexts(request, event):
    """Hook additionalContext the native host delivered in one model request, oldest first."""
    prefix = f"<system-reminder>\n{event} hook additional context: "
    return [
        block["text"].removeprefix(prefix).rpartition("</system-reminder>")[0].strip()
        for message in request["messages"]
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "text" and block["text"].startswith(prefix)
    ]


def test_native_cowork_stream_display(native_binary, tmp_path):
    """Preserve native permission checks while displaying independent routing decisions."""
    plugin = tmp_path / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin/plugin.json").write_text(
        json.dumps({"name": "ug", "version": "1.0.0", "description": "Cowork routing display"})
    )
    cowork_routing.write_plugin(
        plugin,
        {"workspace": "https://workspace.example", "models": ["system.ai.claude-haiku-5-5"]},
        None,
    )
    shutil.copytree(Path(__file__).with_name("cowork_display_tests"), plugin / "tests")
    for command in ("validate", "test"):
        result = subprocess.run(
            [native_binary, "plugin", command, str(plugin)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "(fail)" not in result.stdout + result.stderr, result.stdout + result.stderr


def test_native_cowork_toggles_attribute_messages_requests(native_binary, tmp_path):
    """Inspect native parent and child requests across local off/on commands.

    The upstream model is controlled; this is protocol coverage, not Desktop UI
    or live gateway inference. The managed mod runs in an isolated policy directory.
    An inherited CLI routing flag must not override Cowork controls. Parent requests
    carry the plugin hooks' orchestrator context, including after a manual compaction.
    """
    selected = "system.ai.claude-haiku-4-5"
    parent = "system.ai.claude-sonnet-4-6"
    usage = {"input_tokens": 10, "output_tokens": 2}

    def reply(text):
        return {"content": [{"type": "text", "text": text}], "usage": usage}

    replies = []
    routing_requests = []
    active = orchestrator.active_context(
        "claude", role_plugin=cowork_routing.PLUGIN_NAME, note=cowork_routing.ORCHESTRATOR_NOTE
    )
    assert active is not None
    orchestrator_context = {
        "task_v3": f"{claude_answer_delivery.UNAVAILABLE_CONTEXT}\n\n{active}".strip(),
        "DISABLED": orchestrator.DISABLED_CONTEXT,
    }

    def choose_route(request):
        routing_requests.append(request)
        return {
            "route_selection": [{"route_option": {"model": selected, "harness": "claude"}}],
            "rationale": "Small delegated assignment.",
        }

    with messages_api(replies, route=choose_route) as (base, requests):
        root = tmp_path / "session"
        plugin = tmp_path / "cowork"
        (plugin / ".claude-plugin").mkdir(parents=True)
        (plugin / ".claude-plugin/plugin.json").write_text(
            json.dumps({"name": "ug", "version": "1.0.0"})
        )
        config = {
            "version": 1,
            "workspace": base,
            "profile": "fixture",
            "use_pat": False,
            "models": [selected, parent],
            "headers": {},
            "router_name": "task_v3",
        }
        cowork_routing.write_plugin(plugin, config, None)
        app = root / ".ucode"
        app.mkdir(parents=True)
        (app / "state.json").write_text(
            json.dumps(
                {"state_version": 3, "workspaces": {base: {cowork_routing.ENABLED_STATE_KEY: True}}}
            )
        )
        directory = desktop.claude_desktop_directory(home=root)
        assert directory is not None
        directory.mkdir(parents=True)
        profile = desktop.render_profile(
            model_ids=[selected, parent],
            base_url=base + "/ai-gateway/anthropic",
            helper_command="/runtime/python",
            helper_args=["headers"],
        )
        (directory / f"{desktop.PROFILE_ID}.json").write_text(json.dumps(profile))
        (directory / desktop.META_FILENAME).write_text(
            json.dumps({"appliedId": desktop.PROFILE_ID})
        )
        pricing.write_price_cache(
            pricing.price_cache_path(app / "price-cache", base),
            {
                selected: pricing.ModelPrice(input=Decimal("1"), output=Decimal("5")),
                parent: pricing.ModelPrice(input=Decimal("3"), output=Decimal("15")),
            },
        )
        policy = {}
        _enable_header_mod(policy, install_header_mod(tmp_path / "managed-mod"))
        env = {
            "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
            "DATABRICKS_BEARER": "fixture-token",
            "ENABLE_SMART_ROUTING_V2": "1",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": selected,
        }
        with Session(
            native_binary,
            root,
            env,
            api=base,
            plugin_root=plugin,
            managed_settings=policy,
            model=parent,
            user_settings={"permissions": {"allow": ["Agent"]}},
        ) as session:
            expected_recipes = []
            for phase, (action, recipe) in enumerate(
                [(None, "task_v3"), ("off", "DISABLED"), ("on", "task_v3")]
            ):
                if action:
                    result = session.send(f"/smart-router {action}")
                    assert f"Smart Router is {action}" in result["result"], (
                        result,
                        "".join(session.errors),
                    )
                    assert result["num_turns"] == 0
                    logs = session.send("/smart-router logs")
                    assert logs["num_turns"] == 0
                    assert selected.removeprefix("system.ai.") in logs["result"]
                assignment = {
                    "description": "Read the child assignment",
                    "prompt": "Reply with child done.",
                    "subagent_type": "general-purpose",
                    "run_in_background": False,
                }
                replies.extend(
                    [
                        {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": f"toolu_phase_{phase}",
                                    "name": "Agent",
                                    "input": assignment,
                                }
                            ],
                            "usage": usage,
                        },
                        reply("child done"),
                        reply("parent done"),
                    ]
                )
                result = session.send("Delegate to the child, then say parent done.")
                assert result["result"] == "parent done", result
                child_model = selected if recipe == "task_v3" else parent
                assert [request["model"] for request in requests[-3:]] == [
                    parent,
                    child_model,
                    parent,
                ]
                delegating, child, _ = requests[-3:]
                # Off supersedes earlier active context rather than erasing it.
                prompt_contexts = _hook_contexts(delegating, "UserPromptSubmit")
                assert prompt_contexts[-1] == orchestrator_context[recipe], prompt_contexts
                assert not _hook_contexts(child, "UserPromptSubmit")
                if phase == 1:
                    assert orchestrator_context["task_v3"] in prompt_contexts[:-1]
                expected_recipes.extend([recipe, recipe, recipe])
                records = [
                    json.loads(line)
                    for path in (app / "smart-router/sessions").glob("cowork-*.jsonl")
                    for line in path.read_text().splitlines()
                    if json.loads(line).get("type") == "decision"
                ]
                assert len(records) == (2 if phase == 2 else 1)
                assert records[-1]["selected_model"] == selected
                assert records[-1]["tool_use_id"] == f"toolu_phase_{2 if phase == 2 else 0}"
                count = len(requests)
                for command in (
                    "/smart-router logs",
                    f"/smart-router logs --id {records[-1]['decision_id'][:8]}",
                ):
                    logs = session.send(command)
                    assert logs["num_turns"] == 0
                    assert records[-1]["decision_id"][:8] in logs["result"], (
                        logs,
                        "".join(session.errors),
                    )
                    assert selected.removeprefix("system.ai.") in logs["result"]
                    assert "Reply with child done" in logs["result"]
                report = session.send("/smart-router usage")
                assert report["num_turns"] == 0
                actual = sum(
                    Decimal("0.000060") if request["model"] == parent else Decimal("0.000020")
                    for request in requests
                )
                text = html.unescape(report["result"])
                estimate = re.search(
                    r"\*\*Est\. (?:saved|extra cost): (?:<)?\$[\d,.]+ \(\d+%\)\*\*", text
                )
                assert estimate and estimate.start() < text.index("Actual estimated cost:"), report
                assert "**Requests**" in text and "**Usage by model**" in text, report
                assert "| WHEN | MODEL | BASELINE | WOULD COST | ACTUAL | SAVED |" in text, report
                assert "| MODEL | COST | INPUT | OUTPUT | CACHE READ | CACHE WRITE |" in text, (
                    report
                )
                assert "Completed turns" not in text, report
                assert "Some requests may be missing" not in text, report
                assert f"Actual estimated cost:   ${actual:.6f}" in text, report
                assert (
                    f"Baseline estimated cost: ${Decimal('0.000060') * len(requests):.6f}" in text
                )
                snapshots = list(savings.usage_directory(app, base, agent="cowork").glob("*.json"))
                assert len(snapshots) == 1
                snapshot = json.loads(snapshots[0].read_text())
                for key in ("input_tokens", "output_tokens"):
                    assert sum(entry["usage"][key] for entry in snapshot["entries"]) == sum(
                        response["usage"][key] for response in replies
                    )
                assert snapshot["pending_steps"] == 0 and not snapshot["incomplete_usage"]
                assert len(requests) == count

            # Compaction drops earlier hook context; SessionStart(source=compact) restores it.
            replies.extend(
                [reply("<summary>1. Primary Request: delegate.</summary>"), reply("compacted")]
            )
            session.send("/compact")
            assert session.send("Say compacted.")["result"] == "compacted"
            expected_recipes.extend(["task_v3", "task_v3"])
            assert _hook_contexts(requests[-1], "SessionStart") == [orchestrator_context["task_v3"]]
            assert _hook_contexts(requests[-1], "UserPromptSubmit") == [
                orchestrator_context["task_v3"]
            ]
            snapshot = json.loads(snapshots[0].read_text())

        loaded = subprocess.run(
            [
                sys.executable,
                "-m",
                "ucode.cli",
                "cowork-router-hook",
                "--config",
                str(plugin / "cowork-routing.json"),
                "--host",
                base,
            ],
            input=json.dumps(
                {
                    "hook_event_name": "NativeUsage",
                    "action": "load",
                    "session_id": snapshot["session_id"],
                }
            ),
            env={**os.environ, "HOME": str(root)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert loaded.returncode == 0, loaded.stdout + loaded.stderr
        assert json.loads(loaded.stdout)["snapshot"]["entries"] == snapshot["entries"]
        for incomplete, pending in ((True, 0), (False, 1)):
            partial = {**snapshot, "incomplete_usage": incomplete, "pending_steps": pending}
            priced = subprocess.run(
                loaded.args,
                input=json.dumps(
                    {
                        "hook_event_name": "NativeUsage",
                        "action": "report",
                        "session_id": snapshot["session_id"],
                        "snapshot": partial,
                    }
                ),
                env={**os.environ, "HOME": str(root)},
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert priced.returncode == 0, priced.stderr
            text = html.unescape(json.loads(priced.stdout)["text"])
            assert (
                text.index("Est.")
                < text.index("Some requests may be missing")
                < text.index("Actual estimated cost:")
            )
            assert json.loads(snapshots[0].read_text())["incomplete_usage"] is incomplete
            assert json.loads(snapshots[0].read_text())["pending_steps"] == pending
        snapshots[0].write_text("{")
        corrupt = subprocess.run(
            loaded.args,
            input=json.dumps(
                {
                    "hook_event_name": "NativeUsage",
                    "action": "load",
                    "session_id": snapshot["session_id"],
                }
            ),
            env={**os.environ, "HOME": str(root)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert corrupt.returncode == 0, corrupt.stderr
        assert json.loads(corrupt.stdout) == {"snapshot": None, "incomplete": True}
        assert len(requests) == len(replies)
        assert len(routing_requests) == 2
        assert all(
            request["task"]["prompt"] == "Reply with child done." for request in routing_requests
        )
        assert [request.get("smart_router_recipe_name") for request in requests] == expected_recipes
        assert all(request["caller_field"] == "keep" for request in requests)
