"""Native routing controls across process restarts, without model requests."""

import json
import time
from pathlib import Path

from session import Session

from ucode.constants import SMART_ROUTING_ENV_KEYS
from ucode.smart_routing import config, session_env


def latest_transcript(config_dir, session_id):
    # Each launch has its own cwd, so a resumed id can leave more than one transcript copy.
    copies = sorted(
        config_dir.glob(f"projects/*/{session_id}.jsonl"), key=lambda path: path.stat().st_mtime_ns
    )
    assert copies, f"no transcript for {session_id}"
    return copies[-1]


def test_native_off_survives_resume_without_changing_new_session_defaults(native_binary, tmp_path):
    config_dir = tmp_path / "config"

    def launch(name, *, resume=None, feedback=False, auto=False):
        env = {
            "ENABLE_SMART_ROUTING_V2": "0",
            "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
            "ENABLE_SMART_ROUTER_ORCHESTRATOR": "1",
            "ISAAC_SMART_ROUTER_FEEDBACK": "1" if feedback else "0",
            "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
        }
        auto_picker = None
        if auto:
            env["SMART_ROUTER_CONFIG_VERSION"] = config.SUBAGENT_AUTO_V0_CLAUDE_ONLY
            auto_picker = {
                "model": "ug-auto-sonnet",
                "mainModel": "claude-sonnet-4-6",
                "description": "Auto",
                "storeKey": "test-main",
                "models": [
                    {
                        "model": "claude-sonnet-4-6",
                        "label": "Sonnet",
                        "autoModel": "ug-auto-sonnet",
                    }
                ],
            }
        controls = session_env.start_session(env, directory=tmp_path / f"{name}-controls")
        if auto:
            session_env.set_session_environment(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"), env=env)
        return Session(
            native_binary,
            tmp_path / name,
            env,
            resume=resume,
            config_dir=config_dir,
            auto_picker=auto_picker,
            model="ug-auto-sonnet" if auto else "claude-sonnet-4-6",
            launch_settings={"modelOverrides": {"ug-auto-sonnet": "claude-sonnet-4-6"}}
            if auto
            else None,
        ), controls

    def assert_routing(session, controls, enabled):
        observed = session.observe()["environment"]
        assert observed["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == ("1" if enabled else "0")
        assert observed["ENABLE_SMART_ROUTER_ORCHESTRATOR"] == ("1" if enabled else "0")
        assert session_env.session_routing_enabled(controls) is enabled

    first, controls = launch("first", feedback=True)
    with first:
        assert_routing(first, controls, True)
        result = first.send("/smart-router off")
        assert result["num_turns"] == 0 and result["usage"]["output_tokens"] == 0
        assert "Smart Router is off" in result["result"]
        session_id = result["session_id"]
        assert_routing(first, controls, False)
    transcript = latest_transcript(config_dir, session_id)
    assert transcript.stat().st_size > 0

    # The real plugin store backs the mod's saved-OFF TTL: a stale entry from another conversation
    # must be gone after the next conversation starts, and this one's entry must remain.
    (store_path,) = [
        path
        for path in config_dir.glob("plugins/store/*.json")
        if f"smart-router-off:{session_id}" in path.read_text()
    ]
    saved = json.loads(store_path.read_text())
    saved["smart-router-off:stale-conversation"] = 1
    store_path.write_text(json.dumps(saved))

    resumed, controls = launch("resumed", resume=transcript, feedback=True)
    with resumed:
        assert_routing(resumed, controls, False)
        # Pruning runs after session start returns, so give it a moment.
        deadline = time.monotonic() + 10
        while "smart-router-off:stale-conversation" in store_path.read_text():
            assert time.monotonic() < deadline, "stale saved OFF was never pruned"
            time.sleep(0.1)
        pruned = json.loads(store_path.read_text())
        assert pruned[f"smart-router-off:{session_id}"] >= saved[f"smart-router-off:{session_id}"]
        # Restoring an accepted choice does not require another feedback form.
        result = resumed.send("/smart-router off")
        assert result["session_id"] == session_id
        assert result["num_turns"] == 0 and result["usage"]["output_tokens"] == 0
        assert "Smart Router is off" in result["result"]

        result = resumed.send("/smart-router on")
        assert result["num_turns"] == 0 and result["usage"]["output_tokens"] == 0
        assert "Smart Router is on" in result["result"]
        assert_routing(resumed, controls, True)
    transcript = latest_transcript(config_dir, session_id)

    restored_on, controls = launch("restored-on", resume=transcript)
    with restored_on:
        assert_routing(restored_on, controls, True)
        result = restored_on.send("/smart-router off")
        assert result["session_id"] == session_id
        assert result["num_turns"] == 0 and result["usage"]["output_tokens"] == 0
        assert_routing(restored_on, controls, False)
    transcript = latest_transcript(config_dir, session_id)

    fresh, controls = launch("fresh")
    with fresh:
        assert_routing(fresh, controls, True)

    # Auto's selected model takes precedence over a prior ordinary-mode OFF choice.
    auto_session, controls = launch("auto", resume=transcript, auto=True)
    with auto_session:
        assert_routing(auto_session, controls, True)
        result = auto_session.send("/smart-router off")
        assert result["session_id"] == session_id
        assert result["num_turns"] == 0 and result["usage"]["output_tokens"] == 0
        assert "Choose Auto in /model" in result["result"]
        assert_routing(auto_session, controls, True)
