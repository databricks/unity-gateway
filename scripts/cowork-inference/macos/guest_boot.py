"""Retain bounded guest boot milestones before Desktop can remove its VM logs."""

import json
import os
import re
import threading
import time
from datetime import UTC, datetime
from typing import Any

# The console can contain task output. Only these fixed boot markers are retained.
MARKERS = {
    "kernel_output": b"[KERNEL]",
    "init_started": b"Run /init as init process",
    "vsock_registered": b"NET: Registered PF_VSOCK protocol family",
    "coworkd_started": b"[coworkd] starting coworkd",
    "kernel_panic": b"Kernel panic",
}
READ_LIMIT = 65_536
# shortcut: a final backlog can remain unread, increase the cap if `behind` recurs.
SAMPLE_LIMIT = 2 * 1024 * 1024
# shortcut: later milestones are omitted after 128 events; increase if truncation recurs.
TIMELINE_LIMIT = 128
TIMELINE_MARKERS = {marker: name for name, marker in MARKERS.items() if name != "kernel_output"}
TIMELINE_PATTERN = re.compile(b"|".join(re.escape(marker) for marker in TIMELINE_MARKERS))
HOST_LOAD_INTERVAL_SECONDS = 15
# shortcut: load samples stop after 32 minutes, increase the cap if truncation recurs.
HOST_LOAD_SAMPLE_LIMIT = 128


class GuestBootObserver:
    def __init__(self, source, destination, capability):
        self.source = source
        self.destination = destination
        self.stop_event = threading.Event()
        self.thread = None
        self.identity = None
        self.offset = 0
        self.carry = b""
        self.seen_data = False
        self.events = {}
        self.next_host_load = 0
        self.state: dict[str, Any] = {
            "capability": capability,
            "runId": os.environ.get("GITHUB_RUN_ID"),
            "runAttempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
            "job": os.environ.get("GITHUB_JOB"),
            "commit": os.environ.get("GITHUB_SHA"),
            "scope": "after_terminal_checkpoint",
            "status": "missing",
            "finished": False,
            "events": self.events,
            "timeline": [],
            "hostLoad": {"logicalCpus": os.cpu_count(), "samples": []},
        }
        try:
            stat = source.stat()
            self.identity = (stat.st_dev, stat.st_ino)
            self.offset = stat.st_size
            self.state["status"] = "available"
        except FileNotFoundError:
            pass
        except OSError:
            self.state["status"] = "checkpoint_unavailable"

    def save(self):
        try:
            self.destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.destination.with_name(self.destination.name + ".tmp")
            temporary.write_text(json.dumps(self.state, indent=2))
            temporary.replace(self.destination)
        except OSError:
            pass

    def sample_host_load(self, now, read_load):
        if now < self.next_host_load:
            return
        self.next_host_load = now + HOST_LOAD_INTERVAL_SECONDS
        host_load = self.state["hostLoad"]
        if len(host_load["samples"]) >= HOST_LOAD_SAMPLE_LIMIT:
            host_load["truncated"] = True
        elif read_load is None:
            host_load["unavailable"] = True
        else:
            try:
                load = read_load()
            except OSError:
                host_load["unavailable"] = True
            else:
                host_load["samples"].append(
                    {"observedAt": datetime.now(UTC).isoformat(), "averages1m5m15m": load}
                )

    def observe(self):
        self.sample_host_load(time.monotonic(), getattr(os, "getloadavg", None))
        if self.state["status"] == "checkpoint_unavailable":
            try:
                stat = self.source.stat()
                self.identity = (stat.st_dev, stat.st_ino)
                self.offset = stat.st_size
                self.state["status"] = "available"
            except FileNotFoundError:
                self.state["status"] = "missing"
            except OSError:
                self.save()
                return
            # A late checkpoint cannot attribute any bytes already present to this probe.
            self.state["checkpointLate"] = True
            self.save()
            return
        try:
            with self.source.open("rb") as log:
                stat = os.fstat(log.fileno())
                identity = (stat.st_dev, stat.st_ino)
                if identity != self.identity or stat.st_size < self.offset:
                    if self.state.get("behind"):
                        self.state["lostUnreadData"] = True
                    self.offset = 0
                    self.carry = b""
                    self.identity = identity
                log.seek(self.offset)
                observed_at = datetime.now(UTC).isoformat()
                remaining = min(max(0, stat.st_size - self.offset), SAMPLE_LIMIT)
                while remaining:
                    data = log.read(min(READ_LIMIT, remaining))
                    if not data:
                        break
                    self.offset += len(data)
                    remaining -= len(data)
                    self.seen_data = True
                    self.scan(data, observed_at)
                self.state["behind"] = stat.st_size > self.offset
            self.state["status"] = "available"
        except FileNotFoundError:
            self.state["status"] = "removed" if self.seen_data else "missing"
            if self.seen_data:
                self.state["logRemoved"] = True
            if self.state.get("behind"):
                self.state["lostUnreadData"] = True
                self.state["behind"] = False
            self.save()
            return
        except OSError:
            self.state["status"] = "unreadable"
            self.save()
            return

        self.state["lastObservedAt"] = observed_at
        self.save()

    def scan(self, data, observed_at):
        text = self.carry + data
        normalized = text.replace(b"[KERNEL]", b"")
        for name, marker in MARKERS.items():
            haystack = text if name == "kernel_output" else normalized
            if marker in haystack and name not in self.events:
                self.events[name] = observed_at
        boundary = len(self.carry.replace(b"[KERNEL]", b""))
        for split in range(1, len(b"[KERNEL]")):
            if self.carry.endswith(b"[KERNEL]"[:split]) and data.startswith(b"[KERNEL]"[split:]):
                boundary -= split
                break
        for match in TIMELINE_PATTERN.finditer(normalized):
            if match.end() <= boundary:
                continue
            if len(self.state["timeline"]) == TIMELINE_LIMIT:
                self.state["timelineTruncated"] = True
                break
            self.state["timeline"].append(
                {"event": TIMELINE_MARKERS[match.group()], "observedAt": observed_at}
            )
        self.carry = text[-256:]

    def start(self):
        self.save()

        def sample():
            try:
                while not self.stop_event.is_set():
                    self.observe()
                    if self.stop_event.wait(0.05 if self.state.get("behind") else 1):
                        break
                self.observe()
            except Exception:
                self.state["status"] = "observer_failed"
            finally:
                self.state["finished"] = True
                self.save()

        try:
            self.thread = threading.Thread(target=sample, daemon=True)
            self.thread.start()
        except RuntimeError:
            self.state["status"] = "observer_failed"
            self.save()

    def stop(self):
        self.stop_event.set()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=1)
