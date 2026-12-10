"""Plain-HTTP loopback Mock Unity Gateway & Network Call Recorder on 127.0.0.1.

Zero TLS MITM, zero CA installation, zero /etc/hosts changes, zero elevated privileges.
- Uses `MockGateway` to dispatch whitelisted endpoint groups (`UG_MOCK_WHITELIST`
  or `DEFAULT_WHITELIST`) locally in milliseconds.
- Non-whitelisted endpoints are transparently forwarded over standard HTTPS to
  the real upstream Databricks workspace (`X-UG-Mock-Upstream` or `--upstream`),
  unless `UG_MOCK_STRICT=1` is set (which returns 501 for any unmocked call).
- Records EVERY network call (both mocked and upstream) with redacted structural
  metadata into `<state-dir>/network-calls.jsonl` so endpoints can be whitelisted
  and mocked incrementally with full visibility.
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import ipaddress
import json
import os
import signal
import socketserver
import ssl
import threading
import time
import zlib
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from scripts.mock_llm.gateway import MockGateway, normalize_path_for_report
from scripts.mock_llm.redaction import redact_json, redact_text
from scripts.mock_llm.rules import DeclarativeRule
from scripts.mock_llm.snapshots import SNAPSHOT_WHITELIST_GROUPS, SnapshotStore
from scripts.mock_llm.tls_ephemeral import EphemeralLoopbackTls

_DATABRICKS_HOST_SUFFIXES = (
    ".databricks.com",
    ".databricks.net",
    ".azuredatabricks.net",
    ".gcp.databricks.com",
)


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower().strip("[]")
    if h in ("localhost", "localhost.localdomain", ""):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _should_intercept_host(host: str, extra_hosts: set[str] | None = None) -> bool:
    h = host.strip().lower().strip("[]")
    if not h:
        return False
    if extra_hosts and h in extra_hosts:
        return True
    return any(h == s.lstrip(".") or h.endswith(s) for s in _DATABRICKS_HOST_SUFFIXES)


_HOP_BY_HOP_REQUEST = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
        "expect",
        "x-ug-mock-upstream",
    }
)
_HOP_BY_HOP_RESPONSE = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-length",
    }
)
_MAX_SAMPLE_BYTES = 16384


def _decompress_body(body: bytes, content_encoding: str | None) -> bytes:
    if not body or not content_encoding:
        return body
    enc = content_encoding.lower().strip()
    try:
        if enc == "gzip":
            return gzip.decompress(body)
        if enc == "deflate":
            return zlib.decompress(body)
    except OSError:
        return body
    return body


def _read_chunked_body(rfile: Any) -> bytes:
    chunks: list[bytes] = []
    while True:
        size_line = rfile.readline()
        if not size_line:
            break
        size_str = size_line.split(b";", 1)[0].strip()
        if not size_str:
            break
        chunk_size = int(size_str, 16)
        if chunk_size == 0:
            while True:
                trailer = rfile.readline()
                if not trailer or trailer in (b"\r\n", b"\n"):
                    break
            break
        chunks.append(rfile.read(chunk_size))
        rfile.readline()
    return b"".join(chunks)


def _json_top_keys(raw: bytes, content_encoding: str | None = None) -> list[str]:
    if not raw:
        return []
    decoded = _decompress_body(raw, content_encoding)
    try:
        parsed = json.loads(decoded.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    if isinstance(parsed, dict):
        return sorted(str(k) for k in parsed.keys())[:30]
    if isinstance(parsed, list):
        return [f"<list len={len(parsed)}>"]
    return []


def _structural_sample(raw: bytes, content_encoding: str | None = None) -> Any:
    """Return a tiny, redacted structural preview of a JSON body (no secrets or large payloads)."""
    if not raw:
        return None
    decoded = _decompress_body(raw, content_encoding)
    try:
        parsed = json.loads(decoded[:_MAX_SAMPLE_BYTES].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    def _summarize(val: Any, depth: int = 0) -> Any:
        if depth >= 3:
            if isinstance(val, dict):
                return {"<keys>": sorted(str(k) for k in val.keys())[:10]}
            if isinstance(val, list):
                return f"<list len={len(val)}>"
            return type(val).__name__
        if isinstance(val, dict):
            return {str(k): _summarize(v, depth + 1) for k, v in list(val.items())[:15]}
        if isinstance(val, list):
            preview = [_summarize(item, depth + 1) for item in val[:2]]
            if len(val) > 2:
                preview.append(f"<+{len(val) - 2} more>")
            return preview
        if isinstance(val, str):
            return redact_text(val[:120])
        return val

    return redact_json(_summarize(parsed))


class LoopbackMockLlmServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        default_upstream: str,
        state_dir: Path,
        mode: str = "mock",
        whitelist: set[str] | None = None,
        strict: bool | None = None,
        enable_https_proxy: bool = True,
    ) -> None:
        self.default_upstream = default_upstream.rstrip("/")
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.state_dir / "traffic-index.jsonl"
        self.network_calls_path = self.state_dir / "network-calls.jsonl"
        self.mode = mode
        self.strict = (
            strict if strict is not None else os.environ.get("UG_MOCK_STRICT", "").strip() == "1"
        )
        self.snapshots = SnapshotStore(
            capture_path=self.state_dir / "captured-snapshots.json",
        )
        self.gateway = MockGateway(
            whitelist=whitelist,
            snapshots=self.snapshots,
        )
        self._enable_https_proxy = enable_https_proxy
        self._tls: EphemeralLoopbackTls | None = None
        self.upstream_ssl_ctx = ssl.create_default_context()
        self._lock = threading.Lock()
        self._seq = 0
        self._seen_sample_signatures: set[tuple[str, str, int]] = set()
        self._pat_valid_until: dict[tuple[str, str], float] = {}
        self._seen_upstreams: list[str] = [self.default_upstream] if self.default_upstream else []
        self.intercept_hosts: set[str] = set()
        if self.default_upstream:
            dh = urlsplit(self.default_upstream).hostname
            if dh:
                self.intercept_hosts.add(dh.lower())
        self._recorded_calls: list[dict[str, Any]] = []
        self._blocked_outbound: list[dict[str, Any]] = []
        super().__init__(server_address, _LoopbackHandler)

    @property
    def tls(self) -> EphemeralLoopbackTls | None:
        """Lazily initialize ephemeral TLS certs on first CONNECT (or eagerly in offline mode)."""
        if not self._enable_https_proxy:
            return None
        with self._lock:
            if self._tls is None:
                self._tls = EphemeralLoopbackTls(self.state_dir)
            return self._tls

    def record_blocked_outbound(self, host: str, port: int, *, method: str) -> None:
        entry = {
            "ts": datetime.now(UTC).isoformat(),
            "method": method,
            "host": host,
            "port": port,
            "endpoint_group": "blocked_outbound",
            "handled_by": "blocked_outbound",
            "status": 403,
        }
        with self._lock:
            self._blocked_outbound.append(entry)
        self.record_network_call(entry)

    def get_recorded_calls(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recorded_calls)

    def get_blocked_outbound(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._blocked_outbound)

    def reset_test_state(self, *, use_defaults: bool | None = None) -> None:
        self.gateway.llm_engine.rules.reset(use_defaults=use_defaults)
        with self._lock:
            self._recorded_calls.clear()
            self._blocked_outbound.clear()

    def remember_upstream(self, upstream_url: str) -> None:
        cleaned = upstream_url.rstrip("/")
        if not cleaned:
            return
        with self._lock:
            if cleaned not in self._seen_upstreams:
                self._seen_upstreams.append(cleaned)

    def server_bind(self) -> None:
        """Bind without calling socket.getfqdn('127.0.0.1'), which stalls 30s+ on macOS runners."""
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    def _check_pat_on_upstream(self, upstream_url: str, token: str) -> int | None:
        parsed = urlsplit(upstream_url)
        if not parsed.hostname:
            return None
        conn: http.client.HTTPConnection | None = None
        try:
            if parsed.scheme == "http":
                conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=15.0)
            else:
                conn = http.client.HTTPSConnection(
                    parsed.hostname,
                    parsed.port or 443,
                    timeout=15.0,
                    context=self.upstream_ssl_ctx,
                )
            conn.request(
                "GET",
                "/api/2.0/preview/scim/v2/Me",
                headers={"Host": parsed.netloc, "Authorization": f"Bearer {token}"},
            )
            resp = conn.getresponse()
            resp.read()
            return resp.status
        except Exception:
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def verify_pat_if_needed(self, upstream_url: str, headers: dict[str, str]) -> int | None:
        """For short-lived `dapi...` PATs on inference calls, verify not revoked (5s cache)."""
        auth = headers.get("authorization", "")
        token = ""
        if auth.lower().startswith("bearer "):
            token = auth.split(None, 1)[1].strip()
        elif headers.get("x-databricks-ai-gateway-token"):
            token = headers["x-databricks-ai-gateway-token"].strip()
        if not token.startswith("dapi") or not upstream_url:
            return None
        now = time.monotonic()
        with self._lock:
            candidates = [upstream_url] + [u for u in self._seen_upstreams if u != upstream_url]
            for cand in candidates:
                if self._pat_valid_until.get((cand, token), 0.0) > now:
                    return None
        last_rejected: int | None = None
        for cand in candidates:
            status = self._check_pat_on_upstream(cand, token)
            if status is None:
                return None
            if 200 <= status < 300:
                with self._lock:
                    self._pat_valid_until[(cand, token)] = now + 5.0
                return None
            if status in (401, 403):
                last_rejected = status
        return last_rejected

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def should_capture_sample(self, method: str, norm_path: str, status: int) -> bool:
        sig = (method, norm_path, status)
        with self._lock:
            if sig in self._seen_sample_signatures:
                return False
            self._seen_sample_signatures.add(sig)
            return True

    def record_network_call(self, entry: dict[str, Any]) -> None:
        safe = redact_json(entry)
        line = json.dumps(safe, separators=(",", ":")) + "\n"
        with self._lock:
            self._recorded_calls.append(safe)
            with self.network_calls_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            with self.index_path.open("a", encoding="utf-8") as fh:
                fh.write(line)


class _LoopbackHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: LoopbackMockLlmServer
    _tunneled_host: str = ""

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json_and_close(self, status_code: int, obj: Any) -> None:
        payload = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command.upper() != "HEAD":
            self.wfile.write(payload)
        self.wfile.flush()
        self.close_connection = True

    def do_CONNECT(self) -> None:
        """Transparent HTTPS proxy handler: intercept Databricks hosts via ephemeral TLS, block everything else."""
        target = self.path.strip()
        if ":" in target:
            host, port_s = target.rsplit(":", 1)
            try:
                port = int(port_s)
            except ValueError:
                port = 443
        else:
            host, port = target, 443
        host = host.strip("[]").lower()

        if self.server.tls is None or not _should_intercept_host(host, self.server.intercept_hosts):
            self.server.record_blocked_outbound(host, port, method="CONNECT")
            self._send_json_and_close(
                403,
                {
                    "error": "outbound_network_blocked",
                    "host": host,
                    "port": port,
                },
            )
            return

        self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        self.wfile.flush()
        try:
            tls_ctx = self.server.tls.ssl_context_for_host(host)
            wrapped = tls_ctx.wrap_socket(self.connection, server_side=True)
        except Exception:
            self.close_connection = True
            return
        self.connection = wrapped
        self.rfile = wrapped.makefile("rb", self.rbufsize)
        self.wfile = wrapped.makefile("wb", self.wbufsize)
        self._tunneled_host = host
        self.close_connection = False

    def _handle_control_api(self, method: str, path: str) -> bool:
        """Handle `/__ug_mock/*` declarative test control endpoints."""
        if method == "GET" and path == "/__ug_mock_llm_health":
            tls_inst = self.server._tls
            self._send_json_and_close(
                200,
                {
                    "status": "ok",
                    "mode": self.server.mode,
                    "url": self.server.url,
                    "upstream": self.server.default_upstream,
                    "whitelist": sorted(self.server.gateway.whitelist),
                    "strict": self.server.strict,
                    "ca_cert": str(tls_inst.ca_cert_path) if tls_inst else "",
                    "ca_bundle": str(tls_inst.ca_bundle_path) if tls_inst else "",
                    "ca_spki": tls_inst.ca_spki_sha256 if tls_inst else "",
                },
            )
            return True

        if not path.startswith("/__ug_mock/"):
            return False

        raw_body = self._read_request_body()
        body_obj = json.loads(raw_body.decode("utf-8")) if raw_body else {}

        if method == "POST" and path == "/__ug_mock/reset":
            self.server.reset_test_state(
                use_defaults=body_obj.get("use_defaults"),
            )
            self._send_json_and_close(200, {"status": "reset"})
            return True

        if method == "POST" and path == "/__ug_mock/rules":
            rule = DeclarativeRule.from_dict(body_obj)
            count = self.server.gateway.llm_engine.rules.add_rule(rule)
            self._send_json_and_close(200, {"status": "ok", "rules_count": count})
            return True

        if method == "POST" and path == "/__ug_mock/script":
            steps = [DeclarativeRule.from_dict(s) for s in (body_obj.get("steps") or [])]
            qlen = self.server.gateway.llm_engine.rules.enqueue_script(steps)
            self._send_json_and_close(200, {"status": "ok", "script_queue_len": qlen})
            return True

        if method == "GET" and path == "/__ug_mock/state":
            self._send_json_and_close(200, self.server.gateway.llm_engine.rules.snapshot_state())
            return True

        if method == "GET" and path == "/__ug_mock/calls":
            self._send_json_and_close(200, {"calls": self.server.get_recorded_calls()})
            return True

        if method == "GET" and path == "/__ug_mock/blocked":
            self._send_json_and_close(200, {"blocked": self.server.get_blocked_outbound()})
            return True

        self._send_json_and_close(404, {"error": "unknown_control_endpoint", "path": path})
        return True

    def _read_request_body(self) -> bytes:
        te = self.headers.get("Transfer-Encoding", "").lower()
        if "chunked" in te:
            return _read_chunked_body(self.rfile)
        length_raw = self.headers.get("Content-Length")
        if not length_raw:
            return b""
        try:
            length = int(length_raw)
        except ValueError:
            return b""
        return self.rfile.read(length) if length > 0 else b""

    def _handle_all(self) -> None:
        started = time.monotonic()
        method = self.command.upper()
        path = self.path

        # Plain-HTTP forward proxy request (e.g. GET http://example.com/foo via HTTP_PROXY)
        proxy_target_host = ""
        if path.startswith(("http://", "https://")):
            parsed_abs = urlsplit(path)
            target_host = (parsed_abs.hostname or "").lower()
            target_port = parsed_abs.port or (443 if parsed_abs.scheme == "https" else 80)
            if not _is_loopback_host(target_host) and not _should_intercept_host(
                target_host, self.server.intercept_hosts
            ):
                self.server.record_blocked_outbound(target_host, target_port, method=method)
                self._send_json_and_close(
                    403,
                    {
                        "error": "outbound_network_blocked",
                        "host": target_host,
                        "port": target_port,
                    },
                )
                return
            proxy_target_host = target_host
            path = parsed_abs.path or "/"
            if parsed_abs.query:
                path = f"{path}?{parsed_abs.query}"

        if self._handle_control_api(method, path):
            return

        if self.headers.get("Expect", "").lower() == "100-continue":
            self.send_response_only(100, "Continue")
            self.end_headers()

        req_body = self._read_request_body()
        req_headers = list(self.headers.items())
        seq = self.server.next_seq()

        override = next(
            (
                v.strip()
                for k, v in req_headers
                if k.lower() in ("x-ug-upstream", "x-ug-mock-upstream") and v.strip()
            ),
            "",
        )
        if self._tunneled_host:
            upstream_url = f"https://{self._tunneled_host}"
        elif proxy_target_host and not _is_loopback_host(proxy_target_host):
            upstream_url = f"https://{proxy_target_host}"
        else:
            upstream_url = (override or self.server.default_upstream).rstrip("/")
        if override:
            self.server.remember_upstream(override)
        upstream_host = urlsplit(upstream_url).hostname or self._tunneled_host or ""

        req_encoding = next((v for k, v in req_headers if k.lower() == "content-encoding"), None)
        decoded_req = _decompress_body(req_body, req_encoding)

        if self.server.mode == "mock":
            lower_req_headers = {k.lower(): v for k, v in req_headers}
            group, mock_resp = self.server.gateway.handle(
                method,
                path,
                lower_req_headers,
                decoded_req,
                upstream_host=upstream_host,
            )
            if mock_resp is not None and group == "llm_inference":
                rejected_status = self.server.verify_pat_if_needed(upstream_url, lower_req_headers)
                if rejected_status is not None:
                    err_body = json.dumps(
                        {
                            "error_code": rejected_status,
                            "message": "Invalid access token.",
                        }
                    ).encode()
                    self.send_response(rejected_status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(err_body)
                    self.wfile.flush()
                    self.close_connection = True
                    self.server.record_network_call(
                        {
                            "seq": seq,
                            "ts": datetime.now(UTC).isoformat(),
                            "source": "loopback_proxy",
                            "upstream_host": upstream_host,
                            "method": method,
                            "path": normalize_path_for_report(path),
                            "endpoint_group": group,
                            "handled_by": "mock_pat_rejected",
                            "status": rejected_status,
                            "duration_ms": int((time.monotonic() - started) * 1000),
                        }
                    )
                    return
            if mock_resp is not None:
                self._write_mock_response(
                    seq,
                    started,
                    group,
                    upstream_host,
                    method,
                    path,
                    req_headers,
                    decoded_req,
                    mock_resp,
                )
                return
            if self.server.strict:
                self._write_strict_error(seq, started, group, upstream_host, method, path)
                return
        else:
            from scripts.mock_llm.gateway import classify_endpoint

            group = classify_endpoint(method, path)

        self._forward_upstream(
            seq, started, group, upstream_url, upstream_host, method, path, req_headers, req_body
        )

    def _write_strict_error(
        self,
        seq: int,
        started: float,
        group: str,
        upstream_host: str,
        method: str,
        path: str,
    ) -> None:
        norm_path = normalize_path_for_report(path)
        payload = json.dumps(
            {
                "error": "unmocked_endpoint_in_strict_mode",
                "endpoint_group": group,
                "method": method,
                "path": norm_path,
            }
        ).encode()
        self.send_response(501)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()
        self.close_connection = True
        self.server.record_network_call(
            {
                "seq": seq,
                "ts": datetime.now(UTC).isoformat(),
                "source": "loopback_proxy",
                "upstream_host": upstream_host,
                "method": method,
                "path": norm_path,
                "query_keys": sorted(parse_qs(urlsplit(path).query).keys()),
                "endpoint_group": group,
                "handled_by": "strict_blocked",
                "status": 501,
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        )

    def _write_mock_response(
        self,
        seq: int,
        started: float,
        group: str,
        upstream_host: str,
        method: str,
        path: str,
        req_headers: list[tuple[str, str]],
        decoded_req: bytes,
        mock_resp: Any,
    ) -> None:
        self.send_response(mock_resp.status_code)
        for key, value in mock_resp.headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(mock_resp.body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if method != "HEAD" and mock_resp.body:
            self.wfile.write(mock_resp.body)
        self.wfile.flush()
        self.close_connection = True

        elapsed_ms = int((time.monotonic() - started) * 1000)
        self.server.record_network_call(
            {
                "seq": seq,
                "ts": datetime.now(UTC).isoformat(),
                "source": "loopback_proxy",
                "upstream_host": upstream_host,
                "method": method,
                "path": normalize_path_for_report(path),
                "query_keys": sorted(parse_qs(urlsplit(path).query).keys()),
                "endpoint_group": group,
                "handled_by": "mock",
                "intercepted": True,
                "status": mock_resp.status_code,
                "duration_ms": elapsed_ms,
                "req_header_names": sorted({k.lower() for k, _ in req_headers}),
                "req_json_keys": _json_top_keys(decoded_req),
                **mock_resp.summary,
            }
        )

    def _forward_upstream(
        self,
        seq: int,
        started: float,
        group: str,
        upstream_url: str,
        upstream_host: str,
        method: str,
        path: str,
        req_headers: list[tuple[str, str]],
        req_body: bytes,
    ) -> None:
        parsed = urlsplit(upstream_url)
        norm_path = normalize_path_for_report(path)
        query_keys = sorted(parse_qs(urlsplit(path).query).keys())
        if not parsed.hostname:
            err = json.dumps({"error": "no_upstream_configured"}).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(err)
            self.close_connection = True
            return

        fwd_headers: dict[str, str] = {"Host": parsed.netloc}
        want_plain_for_snapshot = (
            method == "GET"
            and group in SNAPSHOT_WHITELIST_GROUPS
            and group in self.server.gateway.whitelist
        )
        for key, value in req_headers:
            lower = key.lower()
            if lower in _HOP_BY_HOP_REQUEST:
                continue
            if want_plain_for_snapshot and lower == "accept-encoding":
                continue
            fwd_headers[key] = value
        if want_plain_for_snapshot:
            fwd_headers["Accept-Encoding"] = "identity"
        if req_body or method in ("POST", "PUT", "PATCH"):
            fwd_headers["Content-Length"] = str(len(req_body))

        conn: http.client.HTTPConnection | None = None
        captured = bytearray()
        try:
            if parsed.scheme == "http":
                conn = http.client.HTTPConnection(
                    parsed.hostname,
                    parsed.port or 80,
                    timeout=180.0,
                )
            else:
                conn = http.client.HTTPSConnection(
                    parsed.hostname,
                    parsed.port or 443,
                    timeout=180.0,
                    context=self.server.upstream_ssl_ctx,
                )
            conn.request(method, path, body=req_body if req_body else None, headers=fwd_headers)
            resp = conn.getresponse()
            if method not in ("GET", "HEAD") and group in SNAPSHOT_WHITELIST_GROUPS:
                # A write (e.g. CodingAgentConfig create/update) makes cached reads stale.
                self.server.snapshots.invalidate_host(upstream_host)
            resp_headers = list(resp.getheaders())
            content_type = resp.getheader("Content-Type", "").lower()
            resp_encoding = resp.getheader("Content-Encoding")
            raw_cl = resp.getheader("Content-Length")
            is_sse = "text/event-stream" in content_type
            use_chunked = (
                (raw_cl is None or is_sse) and method != "HEAD" and resp.status not in (204, 304)
            )

            self.send_response(resp.status, resp.reason)
            for key, value in resp_headers:
                if key.lower() not in _HOP_BY_HOP_RESPONSE:
                    self.send_header(key, value)
            if use_chunked:
                self.send_header("Transfer-Encoding", "chunked")
            elif raw_cl is not None:
                self.send_header("Content-Length", raw_cl)
            self.send_header("Connection", "close")
            self.end_headers()

            full_capture = bytearray()
            should_snapshot = (
                method == "GET"
                and resp.status == 200
                and group in SNAPSHOT_WHITELIST_GROUPS
                and group in self.server.gateway.whitelist
                and not is_sse
            )
            if method != "HEAD" and resp.status not in (204, 304):
                while True:
                    chunk = resp.read1(16384)
                    if not chunk:
                        break
                    if len(captured) < _MAX_SAMPLE_BYTES:
                        captured.extend(chunk[: _MAX_SAMPLE_BYTES - len(captured)])
                    if should_snapshot and len(full_capture) < 4 * 1024 * 1024:
                        full_capture.extend(chunk)
                    try:
                        if use_chunked:
                            self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                            self.wfile.write(chunk)
                            self.wfile.write(b"\r\n")
                        else:
                            self.wfile.write(chunk)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        break
                if use_chunked:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass

            self.close_connection = True
            if method == "POST" and "/api/2.0/token/delete" in path.lower():
                with self.server._lock:
                    self.server._pat_valid_until.clear()
            if should_snapshot and full_capture:
                plain_body = _decompress_body(bytes(full_capture), resp_encoding)
                lower_hdrs = {k.lower(): v for k, v in req_headers}
                self.server.snapshots.put(
                    upstream_host=upstream_host,
                    method=method,
                    path_and_query=path,
                    headers=lower_hdrs,
                    status_code=resp.status,
                    content_type=content_type.split(";", 1)[0].strip() or "application/json",
                    body=plain_body,
                )
                # Learn real MPS model allowlists from upstream UC MPS list/get metadata so
                # disallowed-model checks return 403.
                if group == "uc_model_provider_services" and resp.status == 200:
                    try:
                        mps_obj = json.loads(plain_body.decode("utf-8"))
                        entries = (
                            mps_obj.get("model_provider_services")
                            if isinstance(mps_obj, dict)
                            and isinstance(mps_obj.get("model_provider_services"), list)
                            else ([mps_obj] if isinstance(mps_obj, dict) else [])
                        )
                        for entry in entries:
                            if not isinstance(entry, dict):
                                continue
                            cfg = entry.get("config")
                            if isinstance(cfg, dict) and cfg.get("allow_all_targets") is False:
                                mps_name = str(entry.get("name") or "").removeprefix(
                                    "model-provider-services/"
                                )
                                targets = {
                                    str(t["model"])
                                    for t in (cfg.get("targets") or [])
                                    if isinstance(t, dict) and t.get("model")
                                }
                                if mps_name and targets:
                                    self.server.gateway.record_mps_allowlist(mps_name, targets)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        pass
                elif group == "anthropic_models" and resp.status == 200:
                    mps_hdr = lower_hdrs.get("databricks-model-provider-service", "").strip()
                    if mps_hdr:
                        try:
                            models_obj = json.loads(plain_body.decode("utf-8"))
                            ids = {
                                str(m["id"])
                                for m in (models_obj.get("data") or [])
                                if isinstance(m, dict) and m.get("id")
                            }
                            if ids:
                                self.server.gateway.record_mps_allowlist(mps_hdr, ids)
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            pass
            elapsed_ms = int((time.monotonic() - started) * 1000)
            req_encoding = next(
                (v for k, v in req_headers if k.lower() == "content-encoding"), None
            )
            entry: dict[str, Any] = {
                "seq": seq,
                "ts": datetime.now(UTC).isoformat(),
                "source": "loopback_proxy",
                "upstream_host": upstream_host,
                "method": method,
                "path": norm_path,
                "query_keys": query_keys,
                "endpoint_group": group,
                "handled_by": "upstream",
                "intercepted": False,
                "status": resp.status,
                "duration_ms": elapsed_ms,
                "req_header_names": sorted({k.lower() for k, _ in req_headers}),
                "req_json_keys": _json_top_keys(req_body, req_encoding),
                "resp_content_type": content_type.split(";", 1)[0].strip(),
                "resp_json_keys": _json_top_keys(bytes(captured), resp_encoding),
            }
            if self.server.should_capture_sample(method, norm_path, resp.status):
                sample = _structural_sample(bytes(captured), resp_encoding)
                if sample is not None:
                    entry["resp_sample"] = sample
            self.server.record_network_call(entry)
        except Exception as exc:
            err = json.dumps(
                {"error": "upstream_forward_failed", "detail": redact_text(str(exc))}
            ).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(err)
            self.close_connection = True
            self.server.record_network_call(
                {
                    "seq": seq,
                    "ts": datetime.now(UTC).isoformat(),
                    "source": "loopback_proxy",
                    "upstream_host": upstream_host,
                    "method": method,
                    "path": norm_path,
                    "query_keys": query_keys,
                    "endpoint_group": group,
                    "handled_by": "upstream",
                    "intercepted": False,
                    "status": 502,
                    "error": type(exc).__name__,
                }
            )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    do_GET = _handle_all
    do_POST = _handle_all
    do_PUT = _handle_all
    do_PATCH = _handle_all
    do_DELETE = _handle_all
    do_HEAD = _handle_all
    do_OPTIONS = _handle_all


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Loopback Mock Unity Gateway for CI")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--upstream", default="")
    parser.add_argument("--mode", choices=("mock", "passthrough"), default="mock")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument(
        "--eager-tls",
        action="store_true",
        help="Generate ephemeral loopback CA certificates before writing ready.json",
    )
    args = parser.parse_args(argv)

    srv = LoopbackMockLlmServer(
        ("127.0.0.1", args.port),
        default_upstream=args.upstream,
        state_dir=args.state_dir,
        mode=args.mode,
    )
    tls_inst = srv.tls if args.eager_tls else None

    def _shutdown(signum: int, _frame: Any) -> None:
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    ready_path = args.state_dir / "ready.json"
    ready_tmp = args.state_dir / "ready.json.tmp"
    ready_tmp.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "url": srv.url,
                "mode": args.mode,
                "upstream": srv.default_upstream,
                "whitelist": sorted(srv.gateway.whitelist),
                "strict": srv.strict,
                "ca_cert": str(tls_inst.ca_cert_path) if tls_inst else "",
                "ca_bundle": str(tls_inst.ca_bundle_path) if tls_inst else "",
                "ca_spki": tls_inst.ca_spki_sha256 if tls_inst else "",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    for attempt in range(10):
        try:
            ready_tmp.replace(ready_path)
            break
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.05)
    print(
        f"[mock-gateway] listening on {srv.url} mode={args.mode} "
        f"whitelist={sorted(srv.gateway.whitelist)}",
        flush=True,
    )
    try:
        srv.serve_forever(poll_interval=0.2)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
