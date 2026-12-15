import json
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts/cowork-inference/macos"
GUEST_BOOT = runpy.run_path(str(SCRIPTS / "guest_boot.py"))
GuestBootObserver = GUEST_BOOT["GuestBootObserver"]
TIMELINE_LIMIT = GUEST_BOOT["TIMELINE_LIMIT"]


def test_guest_boot_observer_records_host_load_when_guest_log_is_missing(tmp_path):
    output = tmp_path / "guest-boot.json"
    observer = GuestBootObserver(tmp_path / "missing", output, "inference-file")
    observer.observe()
    observer.observe()

    result = json.loads(output.read_text())
    assert result["status"] == "missing"
    host_load = result["hostLoad"]
    assert host_load["logicalCpus"] == os.cpu_count()
    if not hasattr(os, "getloadavg"):
        assert host_load["unavailable"] is True
        assert host_load["samples"] == []
    else:
        assert not host_load.get("unavailable")
        assert len(host_load["samples"]) == 1
        sample = host_load["samples"][0]
        assert sample["observedAt"]
        assert len(sample["averages1m5m15m"]) == 3
        assert all(value >= 0 for value in sample["averages1m5m15m"])


def test_host_load_sampling_respects_interval_and_cap(tmp_path):
    observer = GuestBootObserver(tmp_path / "missing", tmp_path / "evidence.json", "inference-file")

    def read_load():
        return (1.0, 2.0, 3.0)

    observer.sample_host_load(0, read_load)
    observer.sample_host_load(14, read_load)
    assert len(observer.state["hostLoad"]["samples"]) == 1

    for second in range(15, 128 * 15, 15):
        observer.sample_host_load(second, read_load)
    host_load = observer.state["hostLoad"]
    assert len(host_load["samples"]) == 128
    assert not host_load.get("truncated")

    def unexpected_read():
        raise AssertionError("must not read after reaching the cap")

    observer.sample_host_load(128 * 15, unexpected_read)
    assert len(host_load["samples"]) == 128
    assert host_load["truncated"] is True


def test_host_load_sampling_preserves_failed_read_and_recovers(tmp_path):
    observer = GuestBootObserver(tmp_path / "missing", tmp_path / "evidence.json", "inference-file")

    def unavailable():
        raise OSError("private error details")

    observer.sample_host_load(0, None)
    observer.sample_host_load(15, unavailable)
    observer.sample_host_load(30, lambda: (1.0, 2.0, 3.0))
    observer.save()
    text = (tmp_path / "evidence.json").read_text()
    host_load = json.loads(text)["hostLoad"]
    assert host_load["unavailable"] is True
    assert [sample["averages1m5m15m"] for sample in host_load["samples"]] == [[1.0, 2.0, 3.0]]
    assert "private error details" not in text


def test_guest_boot_observer_retains_only_new_milestones_after_log_removal(tmp_path):
    log = tmp_path / "coworkd.log"
    log.write_bytes(b"[KERNEL] Run /init as init process old-secret\n")
    output = tmp_path / "evidence" / "guest-boot.json"
    observer = GuestBootObserver(log, output, "routing-off")
    observer.observe()
    assert json.loads(output.read_text())["events"] == {}

    with log.open("ab") as stream:
        stream.write(
            b"[KERNEL] Run /init as init process private-prompt\n"
            b"NET: Registered PF_VSOCK protocol family\n"
            b"[coworkd] starting coworkd private-token\n"
        )
    observer.observe()
    log.unlink()
    observer.observe()

    text = output.read_text()
    result = json.loads(text)
    assert result["status"] == "removed"
    assert result["logRemoved"] is True
    assert set(result["events"]) == {
        "kernel_output",
        "init_started",
        "vsock_registered",
        "coworkd_started",
    }
    assert result["scope"] == "after_terminal_checkpoint"
    assert "private" not in text and "old-secret" not in text


def test_guest_boot_observer_handles_split_markers_and_log_rotation(tmp_path):
    log = tmp_path / "coworkd.log"
    log.write_bytes(b"previous launch " * 100)
    output = tmp_path / "guest-boot.json"
    observer = GuestBootObserver(log, output, "routing-off")
    with log.open("ab") as stream:
        stream.write(b"[KER")
    observer.observe()
    with log.open("ab") as stream:
        stream.write(b"NEL] Run /init as init process\n")
    observer.observe()
    assert set(observer.events) == {"kernel_output", "init_started"}

    # A rename-style rotation keeps a file at least as long as the old offset, so only the
    # inode change shows it is a new log.
    previous_size = log.stat().st_size
    log.rename(log.with_name("coworkd.log.1"))
    log.write_bytes(b"[KERNEL] Kernel panic\n".ljust(previous_size + 1, b" "))
    observer.observe()
    assert set(observer.events) == {"kernel_output", "init_started", "kernel_panic"}
    assert not json.loads(output.read_text()).get("lostUnreadData")


def test_guest_boot_timeline_retains_repeated_milestones_without_private_text(tmp_path):
    log = tmp_path / "coworkd.log"
    output = tmp_path / "guest-boot.json"
    observer = GuestBootObserver(log, output, "inference-file")
    log.write_bytes(b"[coworkd] starting coworkd private-token\nNET: Registered PF_VSOCK ")
    observer.observe()
    with log.open("ab") as stream:
        stream.write(b"protocol family private-prompt\n[coworkd] starting coworkd\n")
    observer.observe()
    observer.observe()
    log.unlink()
    observer.observe()

    text = output.read_text()
    result = json.loads(text)
    assert [event["event"] for event in result["timeline"]] == [
        "coworkd_started",
        "vsock_registered",
        "coworkd_started",
    ]
    assert all(event["observedAt"] for event in result["timeline"])
    assert result["status"] == "removed"
    assert "private" not in text


def test_guest_boot_timeline_handles_marker_split_by_kernel_prefix(tmp_path):
    log = tmp_path / "coworkd.log"
    output = tmp_path / "guest-boot.json"
    observer = GuestBootObserver(log, output, "inference-file")
    log.write_bytes(b"NET: Registered PF_VSOCK protocol famil[KER")
    observer.observe()
    with log.open("ab") as stream:
        stream.write(b"NEL]y\n")
    observer.observe()
    assert [event["event"] for event in json.loads(output.read_text())["timeline"]] == [
        "vsock_registered"
    ]


def test_guest_boot_timeline_is_bounded(tmp_path):
    log = tmp_path / "coworkd.log"
    output = tmp_path / "guest-boot.json"
    observer = GuestBootObserver(log, output, "inference-file")
    marker = b"[coworkd] starting coworkd\n"
    log.write_bytes(marker * TIMELINE_LIMIT)
    observer.observe()
    result = json.loads(output.read_text())
    assert len(result["timeline"]) == TIMELINE_LIMIT
    assert not result.get("timelineTruncated")
    with log.open("ab") as stream:
        stream.write(marker)
    observer.observe()
    result = json.loads(output.read_text())
    assert len(result["timeline"]) == TIMELINE_LIMIT
    assert result["timelineTruncated"] is True


def test_guest_boot_observer_drains_output_larger_than_one_read(tmp_path):
    log = tmp_path / "coworkd.log"
    output = tmp_path / "guest-boot.json"
    observer = GuestBootObserver(log, output, "routing-off")
    log.write_bytes(b"x" * (3 * 65_536) + b"[coworkd] starting coworkd\n")
    observer.observe()
    assert "coworkd_started" in observer.events
    assert json.loads(output.read_text())["behind"] is False


def test_guest_boot_observer_reports_and_catches_up_bounded_backlog(tmp_path):
    log = tmp_path / "coworkd.log"
    output = tmp_path / "guest-boot.json"
    observer = GuestBootObserver(log, output, "routing-off")
    log.write_bytes(b"x" * (3 * 1024 * 1024) + b"[KERNEL] Kernel panic\n")
    observer.observe()
    assert json.loads(output.read_text())["behind"] is True
    assert "kernel_panic" not in observer.events
    observer.observe()
    assert json.loads(output.read_text())["behind"] is False
    assert "kernel_panic" in observer.events


def test_guest_boot_observer_reports_unread_data_lost_on_log_replacement(tmp_path):
    for mode in ("rotation", "truncation"):
        root = tmp_path / mode
        root.mkdir()
        log = root / "coworkd.log"
        output = root / "guest-boot.json"
        observer = GuestBootObserver(log, output, "routing-off")
        log.write_bytes(b"x" * (3 * 1024 * 1024))
        observer.observe()
        assert json.loads(output.read_text())["behind"] is True
        if mode == "rotation":
            log.rename(root / "coworkd.log.old")
        log.write_bytes(b"[KERNEL] Kernel panic\n")
        observer.observe()
        result = json.loads(output.read_text())
        assert result["lostUnreadData"] is True
        assert result["behind"] is False
        assert "kernel_panic" in result["events"]
        observer.observe()
        assert json.loads(output.read_text())["lostUnreadData"] is True


def test_guest_boot_observer_recovers_a_failed_checkpoint_without_reading_stale_data(tmp_path):
    log = tmp_path / "coworkd.log"
    output = tmp_path / "guest-boot.json"
    log.write_bytes(b"[KERNEL] Kernel panic from an unknown earlier launch\n")

    # Filesystem error codes for an invalid parent differ across platforms.
    class UnavailableOnce:
        def __init__(self, path):
            self.path = path
            self.first = True

        def stat(self):
            if self.first:
                self.first = False
                raise PermissionError("transient checkpoint error")
            return self.path.stat()

        def open(self, *args):
            return self.path.open(*args)

    observer = GuestBootObserver(UnavailableOnce(log), output, "routing-off")
    assert observer.state["status"] == "checkpoint_unavailable"
    observer.observe()
    assert observer.state["checkpointLate"] is True
    assert observer.events == {}
    with log.open("ab") as stream:
        stream.write(b"[coworkd] starting coworkd\n")
    observer.observe()
    assert set(observer.events) == {"coworkd_started"}


def test_guest_boot_observer_accepts_new_file_and_survives_evidence_write_failure(tmp_path):
    log = tmp_path / "coworkd.log"
    output = tmp_path / "not-a-directory" / "guest-boot.json"
    output.parent.write_text("file")
    observer = GuestBootObserver(log, output, "routing-off")
    observer.observe()
    assert observer.state["status"] == "missing"
    assert not observer.state.get("logRemoved")
    log.write_bytes(b"[KERNEL] Kernel panic\n")
    observer.observe()
    assert set(observer.events) == {"kernel_output", "kernel_panic"}


def test_guest_boot_observer_samples_while_running(tmp_path):
    log = tmp_path / "coworkd.log"
    output = tmp_path / "guest-boot.json"
    observer = GuestBootObserver(log, output, "routing-off")
    observer.start()
    try:
        log.write_bytes(b"[KERNEL] Kernel panic\n")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if "kernel_panic" in json.loads(output.read_text())["events"]:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("observer did not retain the guest boot event")
    finally:
        observer.stop()
        observer.thread.join(timeout=2)
        assert not observer.thread.is_alive()
    log.unlink()
    assert "kernel_panic" in json.loads(output.read_text())["events"]


def test_guest_boot_observer_stop_keeps_markers_logged_just_before_it(tmp_path):
    log = tmp_path / "coworkd.log"
    output = tmp_path / "guest-boot.json"
    observer = GuestBootObserver(log, output, "routing-off")
    observer.start()
    log.write_bytes(b"[KERNEL] Kernel panic\n")
    observer.stop()
    assert not observer.thread.is_alive()
    assert "kernel_panic" in json.loads(output.read_text())["events"]


def test_terminal_observer_preserves_original_failure(tmp_path):
    log = tmp_path / "coworkd.log"
    output = tmp_path / "guest-boot.json"
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from guest_boot import GuestBootObserver
from terminal import run_observed
log, output = map(Path, sys.argv[2:])
observer = GuestBootObserver(log, output, "routing-off")
def fail(capability):
    assert capability == "routing-off"
    log.write_bytes(b"[KERNEL] Kernel panic private-token\\n[coworkd] starting coworkd\\n")
    raise RuntimeError("original probe failure")
try:
    run_observed("routing-off", observer, fail)
except RuntimeError as error:
    assert str(error) == "original probe failure"
else:
    raise AssertionError("probe failure was swallowed")
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(SCRIPTS), str(log), str(output)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    text = output.read_text()
    evidence = json.loads(text)
    assert "kernel_panic" in evidence["events"]
    assert [event["event"] for event in evidence["timeline"]] == ["kernel_panic", "coworkd_started"]
    assert evidence["hostLoad"]["samples"] or evidence["hostLoad"]["unavailable"]
    assert "private-token" not in text
