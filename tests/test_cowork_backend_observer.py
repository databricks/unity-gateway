import json
import runpy
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

OBSERVER = Path(__file__).parents[1] / "scripts/cowork-inference/mcp-backend-observer.py"


@pytest.fixture
def backend_observer(tmp_path, monkeypatch):
    observer = runpy.run_path(str(OBSERVER))
    namespace = observer["connected_backends"].__globals__
    monkeypatch.setitem(namespace, "os", SimpleNamespace(name="posix"))
    monkeypatch.setitem(namespace, "shutil", SimpleNamespace(which=lambda name: "/bin/" + name))
    backend = {"pid": 4567, "port": 45678}
    endpoint = tmp_path / ".ucode/mcp-proxy/runtime/endpoint.json"
    endpoint.parent.mkdir(parents=True)
    endpoint.write_text(json.dumps(backend))
    warm = {"defaultEnvironment": {"status": "observed", "backends": [backend]}}
    return SimpleNamespace(module=observer, namespace=namespace, backend=backend, warm=warm)


def wait_for_sample(sampler, predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        snapshot = sampler.snapshot()
        if predicate(snapshot):
            return snapshot
        time.sleep(0.005)
    pytest.fail(f"Sampler did not reach expected result: {sampler.snapshot()}")


@pytest.mark.parametrize("command", ["ps", "lsof"])
@pytest.mark.parametrize("failure", ["exit", "timeout", "oserror"])
def test_startup_sampler_recovers_transient_process_inspection(
    backend_observer, tmp_path, monkeypatch, command, failure
):
    observed = backend_observer
    failed = False

    def run(args, **kwargs):
        nonlocal failed
        if Path(args[0]).name == command and not failed:
            failed = True
            if failure == "timeout":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            if failure == "oserror":
                raise OSError("temporary inspection failure")
            return subprocess.CompletedProcess(args, 2)
        output = (
            "1234 1\n" if args[0].endswith("ps") else "p1234\nn127.0.0.1:30000->127.0.0.1:45678\n"
        )
        return subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setitem(observed.namespace, "process", SimpleNamespace(run=run))
    sampler = observed.module["StartupBackendSampler"](
        1234, str(tmp_path), observed.warm, timeout=1, interval=0.01
    )
    try:
        result = wait_for_sample(sampler, lambda sample: sample["status"] == "matched")
        assert result["warmEnvironment"] == "defaultEnvironment"
        assert result["backend"] == observed.backend
        assert result["samples"] >= 2
        assert sampler.stop() == result
    finally:
        sampler.stop()


def test_startup_sampler_persistent_failure_keeps_original_deadline(
    backend_observer, tmp_path, monkeypatch
):
    observed = backend_observer
    clock = [0.0]
    calls = []

    def run(args, **kwargs):
        calls.append(clock[0])
        assert 0 < kwargs["timeout"] <= 0.12 - clock[0] + 1e-9
        clock[0] += min(0.04, kwargs["timeout"])
        return subprocess.CompletedProcess(args, 2)

    monkeypatch.setitem(observed.namespace, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setitem(observed.namespace, "process", SimpleNamespace(run=run))
    sampler = observed.module["StartupBackendSampler"](
        1234, str(tmp_path), observed.warm, timeout=0.12, interval=0.001
    )
    try:
        result = wait_for_sample(sampler, lambda sample: sample["samples"] == 3)
        assert result["status"] == "unavailable"
        assert clock[0] == pytest.approx(0.12)
        time.sleep(0.02)
        assert len(calls) == 3
        assert sampler.snapshot() == result
    finally:
        sampler.stop()


@pytest.mark.parametrize("prerequisite", ["unsupported", "missing-ps", "invalid-pid", "empty-home"])
def test_startup_sampler_stops_on_invalid_prerequisite(
    backend_observer, tmp_path, monkeypatch, prerequisite
):
    observed = backend_observer
    if prerequisite == "unsupported":
        monkeypatch.setitem(observed.namespace, "os", SimpleNamespace(name="nt"))
    if prerequisite == "missing-ps":
        monkeypatch.setitem(observed.namespace, "shutil", SimpleNamespace(which=lambda _: None))

    def run(*_args, **_kwargs):
        pytest.fail("Invalid prerequisites must not launch process inspection")

    monkeypatch.setitem(observed.namespace, "process", SimpleNamespace(run=run))
    sampler = observed.module["StartupBackendSampler"](
        0 if prerequisite == "invalid-pid" else 1234,
        "" if prerequisite == "empty-home" else str(tmp_path),
        observed.warm,
        timeout=1,
        interval=0.001,
    )
    try:
        result = wait_for_sample(sampler, lambda sample: sample["samples"] > 0)
        assert result["status"] == "unavailable"
        time.sleep(0.02)
        assert sampler.snapshot() == result
        assert result["samples"] == 1
    finally:
        sampler.stop()


def test_startup_sampler_stop_discards_inflight_observation(
    backend_observer, tmp_path, monkeypatch
):
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def run(args, **_kwargs):
        entered.set()
        assert release.wait(3)
        finished.set()
        raise OSError("inspection failed after stop")

    monkeypatch.setitem(backend_observer.namespace, "process", SimpleNamespace(run=run))
    sampler = backend_observer.module["StartupBackendSampler"](
        1234, str(tmp_path), backend_observer.warm, timeout=1, interval=0.001
    )
    try:
        assert entered.wait(3)
        stopped = sampler.stop()
        release.set()
        assert finished.wait(3)
        time.sleep(0.02)
        assert sampler.snapshot() == stopped
    finally:
        release.set()
        sampler.stop()


@pytest.mark.parametrize(
    "warmups",
    [None, {}, {"defaultEnvironment": {"status": "unavailable", "backends": []}}],
)
def test_startup_sampler_without_warm_backend_does_not_inspect(
    backend_observer, tmp_path, monkeypatch, warmups
):
    calls = []

    def run(args, **_kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 2)

    monkeypatch.setitem(backend_observer.namespace, "process", SimpleNamespace(run=run))
    sampler = backend_observer.module["StartupBackendSampler"](
        1234, str(tmp_path), warmups, timeout=0.01, interval=0.001
    )
    try:
        time.sleep(0.03)
        assert calls == []
        assert sampler.snapshot() == {"status": "unavailable", "desktopPid": 1234, "samples": 0}
    finally:
        sampler.stop()
