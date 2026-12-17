"""Real UG/native Claude launch with loopback endpoint rates and prepared Messages replies."""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from tests.endpoint_rates_transport import SYNTHETIC_BEARER, WORKSPACE, EndpointRatesTransport
from tests.native_claude.messages_api import messages_api
from tests.native_claude.session import Session
from tests.native_claude.test_mod import _recorded_usage
from ucode.smart_routing import pricing, routing, savings
from ucode.workspace import workspace_key

MAIN_MODEL = "system.ai.claude-opus-4-8"
DEFAULT_MODEL = "system.ai.claude-opus-4-6"
ROUTABLE_MODELS = ["system.ai.claude-sonnet-4-6", "system.ai.claude-haiku-4-5"]
MODEL_SERVICES = sorted([MAIN_MODEL, DEFAULT_MODEL, *ROUTABLE_MODELS])
WORKSPACE_ID = "111"


class SavingsRatesEndpoint(EndpointRatesTransport):
    def __init__(self, *args, route_selection, **kwargs):
        super().__init__(*args, **kwargs)
        handler = self.server.RequestHandlerClass
        original_post = handler.do_POST

        def do_post(request):
            if request.path != "/ai-gateway/routing/v1/routes:select":
                return original_post(request)
            request.rfile.read(int(request.headers.get("Content-Length", "0")))
            body = json.dumps(route_selection).encode()
            request.send_response(200)
            request.send_header("Content-Type", "application/json")
            request.send_header("Content-Length", str(len(body)))
            request.end_headers()
            request.wfile.write(body)
            request.wfile.flush()
            request.close_connection = True

        handler.do_POST = do_post


def test_savings_rates_endpoint_serves_route_selection(tmp_path, monkeypatch):
    import ssl
    import urllib.request

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with SavingsRatesEndpoint(
        tmp_path / "tls", {"model_service_rates": []}, route_selection={"route_selection": []}
    ) as transport:
        proxy = f"http://127.0.0.1:{transport.server.server_port}"
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"https": proxy}),
            urllib.request.HTTPSHandler(
                context=ssl.create_default_context(cafile=str(transport.ca))
            ),
        )
        request = urllib.request.Request(
            WORKSPACE + "/ai-gateway/routing/v1/routes:select", data=b"{}", method="POST"
        )
        with opener.open(request) as response:
            assert json.load(response) == {"route_selection": []}


_LAUNCH = """
import sys, threading
from ucode.agents import claude
from ucode.smart_routing import v2
from ucode.workspace import pin

binary, workspace, workspace_id, model, settings, *native_args = sys.argv[1:]
managed = claude._managed_settings_path()
assert managed is None or not managed.exists(), 'Native launch test needs an isolated managed-settings directory'
pin(workspace, workspace_id)
try:
    v2.launch_claude(
        {'workspace': workspace, 'workspace_id': workspace_id},
        ['-p', '--input-format', 'stream-json', '--output-format', 'stream-json',
         '--verbose', '--setting-sources', 'user', '--settings', settings,
         '--tools', '', '--permission-mode', 'default', *native_args],
        binary=binary, user_settings_path=claude.CLAUDE_USER_SETTINGS_PATH,
        launch_model=model, compose_settings=claude._compose_v2_settings,
        launch_model_args=claude._launch_model_args, model_name=claude._maybe_add_1m_suffix,
    )
finally:
    # Collect the background result before this fixture process retires.
    for worker in threading.enumerate():
        if worker.name == 'ug-savings-prices':
            worker.join(timeout=35)
            assert not worker.is_alive(), 'Endpoint refresh did not finish'
"""


class SavingsLaunch(Session):
    """Reuse the native stream driver, with UG constructing all launch options and plugins."""

    def __init__(self, binary, root, transport, api, *, resume=None, model=MAIN_MODEL):
        self.root = root
        self.transport = transport
        self.env = {
            **transport.child_environment(root),
            "CLAUDE_CONFIG_DIR": str(root / ".claude"),
            "DATABRICKS_BEARER": SYNTHETIC_BEARER,
            "ANTHROPIC_BASE_URL": api,
            "ANTHROPIC_API_KEY": "local-messages-fixture",
            "SMART_ROUTER_CONFIG_VERSION": "subagent_orch_savings_v0_blind_subagent_model",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_MAX_RETRIES": "0",
            "CLAUDE_CODE_ELEGANT_MEADOW": "1",
            "DISABLE_AUTOUPDATER": "1",
            "TMPDIR": str(root / "tmp"),
        }
        (root / "tmp").mkdir(exist_ok=True)
        self.user_settings = root / ".claude/settings.json"
        self.user_settings.parent.mkdir(exist_ok=True)
        self.user_settings.write_text(
            json.dumps(
                {
                    "modelPicker": {"options": [{"model": model} for model in ROUTABLE_MODELS]},
                    "env": {
                        "ANTHROPIC_MODEL": DEFAULT_MODEL,
                        "ANTHROPIC_DEFAULT_OPUS_MODEL": DEFAULT_MODEL,
                        "ANTHROPIC_DEFAULT_SONNET_MODEL": ROUTABLE_MODELS[0],
                        "ANTHROPIC_DEFAULT_HAIKU_MODEL": ROUTABLE_MODELS[1],
                    },
                }
            )
        )
        self.original_settings = self.user_settings.read_bytes()
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-P",
                "-c",
                _LAUNCH,
                binary,
                WORKSPACE,
                WORKSPACE_ID,
                model,
                str(self.user_settings),
                *(["--resume", resume] if resume is not None else []),
            ],
            cwd=root,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.lines = queue.Queue()
        self.errors = []
        self.readers = [
            threading.Thread(
                target=lambda: [self.lines.put(line) for line in self.proc.stdout], daemon=True
            ),
            threading.Thread(target=lambda: self.errors.extend(self.proc.stderr), daemon=True),
        ]
        for reader in self.readers:
            reader.start()

    def settings(self):
        paths = list((self.root / ".ucode").glob("claude-v2-*/settings.json"))
        assert len(paths) == 1, paths
        return paths[0], json.loads(paths[0].read_text())

    def __exit__(self, exc_type, *_args):
        self.transport.release.set()
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=40)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait(timeout=5)
            raise
        finally:
            for reader in self.readers:
                reader.join(timeout=5)
            self.proc.stdout.close()
            self.proc.stderr.close()
        if exc_type is None:
            assert self.proc.returncode == 0, "".join(self.errors)
            assert self.user_settings.read_bytes() == self.original_settings


def _cache_path(directory, workspace_id=WORKSPACE_ID):
    return pricing.price_cache_path(directory, workspace_key(WORKSPACE, workspace_id))


def _assert_launch_options(session):
    path, settings = session.settings()
    options = settings["pluginConfigs"]["ug-smart-router"]["options"]
    assert options["savings_pricer"] == [
        sys.executable,
        "-P",
        "-m",
        "ucode.smart_routing.savings",
        "--price-cache",
        str(_cache_path(path.parent)),
    ]
    assert options["savings_usage_dir"] == str(
        savings.usage_directory(session.root / ".ucode", workspace_key(WORKSPACE, WORKSPACE_ID))
    )
    assert Path(options["savings_usage_dir"]) != path.parent
    assert settings["env"]["ENABLE_SMART_ROUTING_SAVINGS"] == "1"
    assert settings["env"]["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "1"
    return options


def _assert_rates_request(transport):
    assert transport.validation_finished.wait(timeout=10)
    # Route validation, then the query POST (404 while its flag is off) and its fallback GET.
    assert transport.targets == ["rates.test:443"] * 3
    assert len(transport.validation_requests) == 1
    validation = transport.validation_requests[0]
    assert validation["body"] == {
        "route_options": [{"model": model, "harness": "claude"} for model in ROUTABLE_MODELS],
        "route_selector": {"router_name": routing.ROUTER_NAME},
    }
    for name in ("x-databricks-org-id", "x-databricks-workspace-id"):
        assert validation["headers"][name] == WORKSPACE_ID
    assert validation["headers"]["authorization"] == f"Bearer {SYNTHETIC_BEARER}"
    # The query endpoint answers 404 (its flag is off); the fallback GET carries the same names.
    assert len(transport.post_requests) == 1
    post = transport.post_requests[0]
    assert post["path"] == "/api/ai-gateway/v2/endpoint-rates:queryEndpointRates"
    assert post["body"] == {"model_sources": MODEL_SERVICES}
    for name in ("x-databricks-org-id", "x-databricks-workspace-id"):
        assert post["headers"][name] == WORKSPACE_ID
    assert post["headers"]["authorization"] == f"Bearer {SYNTHETIC_BEARER}"
    assert len(transport.requests) == 1
    request = transport.requests[0]
    url = urlsplit(request["path"])
    assert url.path == "/api/ai-gateway/v2/endpoint-rates:batchGet"
    assert parse_qsl(url.query) == [
        ("databricks_hosted_model_services", model) for model in MODEL_SERVICES
    ]
    for name in ("x-databricks-org-id", "x-databricks-workspace-id"):
        assert request["headers"][name] == WORKSPACE_ID
    assert request["headers"]["authorization"] == f"Bearer {SYNTHETIC_BEARER}"


def test_savings_launch_completes_a_turn_before_rates_arrive(native_binary, tmp_path):
    root = tmp_path / "session"
    other_cache = _cache_path(root / ".ucode", "222")
    pricing.write_price_cache(other_cache, {MAIN_MODEL: pricing.ModelPrice(input=Decimal("99"))})
    other_bytes = other_cache.read_bytes()
    payload = {
        "model_service_rates": [
            {
                "model_service": model,
                "costs": [
                    {
                        "unit": "USD",
                        "token_costs": [
                            {"token_type": "TOKEN_TYPE_INPUT", "cost": "1"},
                            {"token_type": "TOKEN_TYPE_OUTPUT", "cost": "5"},
                        ],
                    }
                ],
            }
            for model in MODEL_SERVICES
        ]
    }
    replies = [
        {
            "content": [{"type": "text", "text": "before rates"}],
            "usage": {"input_tokens": 7, "output_tokens": 11},
        },
        {
            "content": [{"type": "text", "text": "after rates"}],
            "usage": {"input_tokens": 13, "output_tokens": 17},
        },
    ]
    with (
        SavingsRatesEndpoint(
            tmp_path / "tls", payload, hold=True, route_selection={"route_selection": []}
        ) as transport,
        messages_api(replies) as (api, requests),
        SavingsLaunch(native_binary, root, transport, api) as session,
    ):
        assert transport.requested.wait(timeout=15)
        assert session.send("Reply with before rates.")["result"] == "before rates"
        assert not transport.release.is_set() and not transport.finished.is_set()
        options = _assert_launch_options(session)
        cache_path = Path(options["savings_pricer"][-1])
        assert not cache_path.exists()
        usage = Path(options["savings_usage_dir"])
        _recorded_usage(usage, 1, output_tokens=11)
        _assert_rates_request(transport)

        released_at = time.time()
        transport.release.set()
        deadline = time.monotonic() + 10
        while not cache_path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pricing.read_price_cache(cache_path) == {
            model.removeprefix("system.ai."): pricing.ModelPrice(
                input=Decimal("1"), output=Decimal("5")
            )
            for model in MODEL_SERVICES
        }
        cache = json.loads(cache_path.read_text())
        for price in cache["models"].values():
            assert released_at <= price["fetched_at"] <= time.time()
        assert session.send("Reply with after rates.")["result"] == "after rates"
        recorded = _recorded_usage(usage, 1, output_tokens=28)
        assert recorded["entries"][0]["usage"]["input_tokens"] == 20
        assert recorded["entries"][0]["baseline"] == MAIN_MODEL
        assert recorded["entries"][0]["served"] == MAIN_MODEL
        assert [request["model"] for request in requests] == [MAIN_MODEL, MAIN_MODEL]
    assert not cache_path.parent.exists()
    assert other_cache.read_bytes() == other_bytes


@pytest.mark.parametrize(
    "disconnect,cached",
    [
        pytest.param(False, False, id="http-error-cold-cache"),
        pytest.param(True, True, id="closed-connection-prior-cache"),
    ],
)
def test_savings_launch_survives_failed_rate_refresh(native_binary, tmp_path, disconnect, cached):
    root = tmp_path / "session"
    replies = [
        {
            "content": [{"type": "text", "text": "rates unavailable"}],
            "usage": {"input_tokens": 7, "output_tokens": 11},
        }
    ]
    with (
        SavingsRatesEndpoint(
            tmp_path / "tls",
            {},
            status=503,
            disconnect=disconnect,
            hold=True,
            route_selection={"route_selection": []},
        ) as transport,
        messages_api(replies) as (api, requests),
        SavingsLaunch(native_binary, root, transport, api) as session,
    ):
        assert session.send("Reply with rates unavailable.")["result"] == "rates unavailable"
        options = _assert_launch_options(session)
        cache = Path(options["savings_pricer"][-1])
        if cached:
            pricing.write_price_cache(cache, {MAIN_MODEL: pricing.ModelPrice(input=Decimal("7"))})
        before = cache.read_bytes() if cached else None
        transport.release.set()
        assert transport.finished.wait(timeout=10)
        _assert_rates_request(transport)
        recorded = _recorded_usage(Path(options["savings_usage_dir"]), 1, output_tokens=11)
        if not cached:
            result = subprocess.run(
                [
                    *options["savings_pricer"],
                    "--usage",
                    str(Path(options["savings_usage_dir"]) / f"{recorded['session_id']}.json"),
                ],
                input="",
                capture_output=True,
                text=True,
                timeout=10,
                env=session.env,
                cwd=root,
            )
            assert result.returncode == 0, result.stderr
            assert json.loads(result.stdout) == {"savings": None}
        assert [request["model"] for request in requests] == [MAIN_MODEL]
        assert (cache.read_bytes() if cache.exists() else None) == before
    assert not cache.parent.exists()
    assert not _cache_path(root / ".ucode").exists()


@pytest.mark.parametrize(
    ("turn_off", "idle_days"),
    [(False, 0), (True, 0), (False, 29), (True, 40)],
    ids=["enabled", "off-before-exit", "recent", "expired-after-off"],
)
def test_savings_survive_native_exit_and_new_ug_resume_process(
    native_binary, tmp_path, turn_off, idle_days
):
    root = tmp_path / "session"
    replies = [
        {
            "content": [{"type": "text", "text": word}],
            "usage": {"input_tokens": inputs, "output_tokens": outputs},
        }
        for word, inputs, outputs in [("first", 7, 11), ("resumed", 13, 17), ("fresh", 3, 5)]
    ]
    # Accounting must survive even when no prices can be shown.
    with (
        SavingsRatesEndpoint(
            tmp_path / "tls", {"model_service_rates": []}, route_selection={"route_selection": []}
        ) as transport,
        messages_api(replies) as (api, requests),
    ):
        with SavingsLaunch(native_binary, root, transport, api) as first:
            result = first.send("Reply with first.")
            assert result["result"] == "first"
            session_id = result["session_id"]
            launch_path, _ = first.settings()
            options = _assert_launch_options(first)
            usage = Path(options["savings_usage_dir"]) / f"{session_id}.json"
            if turn_off:
                assert "Smart Router is off" in first.send("/smart-router off")["result"]
        assert not launch_path.parent.exists()
        assert usage.is_file(), "Native exit removed the session's accounting"
        initial = _recorded_usage(usage, 1, output_tokens=11)
        assert initial["session_id"] == session_id
        assert initial["start_model"] == initial["first_main_model"] == MAIN_MODEL
        if idle_days:
            modified = time.time() - idle_days * 24 * 60 * 60
            os.utime(usage, (modified, modified))

        with SavingsLaunch(
            native_binary, root, transport, api, resume=session_id, model=ROUTABLE_MODELS[0]
        ) as resumed:
            result = resumed.send("Reply with resumed.")
            assert result["result"] == "resumed"
            assert result["session_id"] == session_id
            resumed_usage = (
                Path(_assert_launch_options(resumed)["savings_usage_dir"]) / f"{session_id}.json"
            )
            assert resumed_usage == usage
        expired = idle_days > 30
        continued = _recorded_usage(usage, 1 if expired else 2, output_tokens=17 if expired else 28)
        baseline = ROUTABLE_MODELS[0] if expired else MAIN_MODEL
        assert continued["start_model"] == continued["first_main_model"] == baseline
        assert continued["first_prompt_seen"] is True
        assert continued["user_switched"] is (not expired)
        assert sum(entry["usage"]["input_tokens"] for entry in continued["entries"]) == (
            13 if expired else 20
        )
        if not expired:
            assert continued["entries"][0] == initial["entries"][0]
        before_fresh = usage.read_bytes()

        with SavingsLaunch(native_binary, root, transport, api, model=ROUTABLE_MODELS[0]) as fresh:
            result = fresh.send("Reply with fresh.")
            assert result["result"] == "fresh"
            assert result["session_id"] != session_id
            fresh_usage = (
                Path(_assert_launch_options(fresh)["savings_usage_dir"])
                / f"{result['session_id']}.json"
            )
            assert fresh_usage != usage
        new = _recorded_usage(fresh_usage, 1, output_tokens=5)
        assert new["start_model"] == ROUTABLE_MODELS[0]
        assert new["first_main_model"] == ROUTABLE_MODELS[0]
        assert new["user_switched"] is False
        assert new["entries"][0]["usage"]["input_tokens"] == 3
        assert usage.read_bytes() == before_fresh
    assert [request["model"] for request in requests] == [MAIN_MODEL, *([ROUTABLE_MODELS[0]] * 2)]
