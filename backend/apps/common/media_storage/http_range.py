"""Bounded loopback HTTP proxy for FFprobe's ranged R2 reads."""

import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import requests

RANGE_RESPONSE_CHUNK_BYTES = 4 * 1024 * 1024
RANGE_TOTAL_BUDGET_BYTES = 16 * 1024 * 1024
UPSTREAM_TIMEOUT = (5, 20)
STREAM_CHUNK_BYTES = 64 * 1024


class R2RangeProbeProxy:
    """Expose only capped byte ranges from one presigned R2 object to FFprobe.

    The signed URL is held only in this process and is never written to logs or
    returned to the caller. FFprobe talks to an ephemeral 127.0.0.1 server;
    open-ended requests are clipped and a full-object response is refused.
    """

    def __init__(self, *, signed_url, object_size, content_type, expected_etag=None):
        parsed_url = urlsplit(signed_url)
        if (
            parsed_url.scheme != "https"
            or not parsed_url.netloc
            or parsed_url.username
            or parsed_url.password
        ):
            raise ValueError("R2 presigned GET URL must use HTTPS.")
        if not isinstance(object_size, int) or object_size < 1:
            raise ValueError("R2 object size must be a positive integer.")

        self._signed_url = signed_url
        self._expected_etag = expected_etag
        self._object_size = object_size
        self._content_type = content_type or "application/octet-stream"
        self._token = secrets.token_urlsafe(24)
        self._lock = threading.Lock()
        self._stats = {
            "range_requests": 0,
            "bytes_retrieved": 0,
            "http_requests": 0,
        }
        self._reserved_bytes = 0
        self._failure_code = ""
        self._total_budget = min(
            RANGE_TOTAL_BUDGET_BYTES,
            max(0, object_size - 1),
        )

        proxy = self

        class RangeRequestHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _format, *_args):
                # BaseHTTPRequestHandler would log the URL path/token.
                return

            def _is_probe_path(self):
                return self.path == f"/probe/{proxy._token}"

            def _write_headers(self, status_code, headers=None):
                self.send_response(status_code)
                for name, value in (headers or {}).items():
                    self.send_header(name, str(value))
                self.send_header("Connection", "close")
                self.end_headers()

            def do_HEAD(self):
                with proxy._lock:
                    proxy._stats["http_requests"] += 1
                if not self._is_probe_path():
                    self._write_headers(404, {"Content-Length": "0"})
                    return
                self._write_headers(200, {
                    "Accept-Ranges": "bytes",
                    "Content-Length": proxy._object_size,
                    "Content-Type": proxy._content_type,
                })

            def do_GET(self):
                with proxy._lock:
                    proxy._stats["http_requests"] += 1
                if not self._is_probe_path():
                    self._write_headers(404, {"Content-Length": "0"})
                    return

                requested_range = self.headers.get("Range", "")
                bounds = proxy._parse_range(requested_range)
                if bounds is None:
                    self._write_headers(416, {
                        "Accept-Ranges": "bytes",
                        "Content-Range": f"bytes */{proxy._object_size}",
                        "Content-Length": "0",
                    })
                    proxy._set_failure("range_not_supported")
                    return

                start, requested_end = bounds
                if start >= proxy._object_size:
                    self._write_headers(416, {
                        "Content-Range": f"bytes */{proxy._object_size}",
                        "Content-Length": "0",
                    })
                    proxy._set_failure("range_out_of_bounds")
                    return

                with proxy._lock:
                    remaining_budget = (
                        proxy._total_budget
                        - proxy._stats["bytes_retrieved"]
                        - proxy._reserved_bytes
                    )
                if remaining_budget <= 0:
                    self._write_headers(413, {"Content-Length": "0"})
                    proxy._set_failure("range_budget_exceeded")
                    return

                end = min(
                    requested_end,
                    proxy._object_size - 1,
                    start + RANGE_RESPONSE_CHUNK_BYTES - 1,
                    start + remaining_budget - 1,
                )
                if end < start:
                    self._write_headers(413, {"Content-Length": "0"})
                    proxy._set_failure("range_budget_exceeded")
                    return

                range_header = f"bytes={start}-{end}"
                expected_length = end - start + 1
                with proxy._lock:
                    proxy._stats["range_requests"] += 1
                    proxy._reserved_bytes += expected_length

                try:
                    upstream = requests.get(
                        proxy._signed_url,
                        headers={
                            "Range": range_header,
                            **({"If-Match": proxy._expected_etag} if proxy._expected_etag else {}),
                        },
                        stream=True,
                        allow_redirects=False,
                        timeout=UPSTREAM_TIMEOUT,
                    )
                except requests.RequestException:
                    proxy._set_failure("range_transport_error")
                    self._write_headers(502, {"Content-Length": "0"})
                    proxy._release_reservation(expected_length)
                    return

                try:
                    if proxy._expected_etag and upstream.headers.get("ETag") != proxy._expected_etag:
                        proxy._set_failure("source_identity_changed")
                        self._write_headers(502, {"Content-Length": "0"})
                        return
                    if upstream.status_code == 404:
                        proxy._set_failure("object_not_found")
                        self._write_headers(404, {"Content-Length": "0"})
                        return
                    if upstream.status_code >= 500:
                        proxy._set_failure("range_transport_error")
                        self._write_headers(502, {"Content-Length": "0"})
                        return
                    if upstream.status_code != 206:
                        # In particular, never relay a 200 response that could
                        # contain the complete video after Range was ignored.
                        proxy._set_failure("range_not_supported")
                        self._write_headers(502, {"Content-Length": "0"})
                        return

                    content_range = upstream.headers.get("Content-Range", "")
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
                    if not match or tuple(map(int, match.groups())) != (
                        start,
                        end,
                        proxy._object_size,
                    ):
                        proxy._set_failure("range_response_invalid")
                        self._write_headers(502, {"Content-Length": "0"})
                        return

                    content_length = upstream.headers.get("Content-Length")
                    if content_length and int(content_length) != expected_length:
                        proxy._set_failure("range_response_invalid")
                        self._write_headers(502, {"Content-Length": "0"})
                        return

                    self._write_headers(206, {
                        "Accept-Ranges": "bytes",
                        "Content-Range": content_range,
                        "Content-Length": expected_length,
                        "Content-Type": upstream.headers.get(
                            "Content-Type", proxy._content_type
                        ),
                    })

                    delivered = 0
                    client_closed = False
                    try:
                        for chunk in upstream.iter_content(STREAM_CHUNK_BYTES):
                            if not chunk:
                                continue
                            if delivered + len(chunk) > expected_length:
                                proxy._set_failure("range_response_invalid")
                                break
                            delivered += len(chunk)
                            with proxy._lock:
                                proxy._stats["bytes_retrieved"] += len(chunk)
                            try:
                                self.wfile.write(chunk)
                                self.wfile.flush()
                            except (BrokenPipeError, ConnectionResetError):
                                # FFprobe closes a response when it seeks elsewhere.
                                client_closed = True
                                break
                    except requests.RequestException:
                        proxy._set_failure("range_transport_error")
                    if not client_closed and delivered != expected_length:
                        if not proxy.failure_code:
                            proxy._set_failure("range_response_incomplete")
                finally:
                    upstream.close()
                    proxy._release_reservation(expected_length)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), RangeRequestHandler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="r2-ffprobe-range-proxy",
            daemon=True,
        )

    def _parse_range(self, value):
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", str(value or "").strip())
        if not match:
            return None
        first, last = match.groups()
        if not first:
            if not last:
                return None
            suffix_length = int(last)
            if suffix_length < 1:
                return None
            return max(0, self._object_size - suffix_length), self._object_size - 1
        start = int(first)
        end = int(last) if last else self._object_size - 1
        return start, end

    def _set_failure(self, code):
        with self._lock:
            if not self._failure_code:
                self._failure_code = code

    def _release_reservation(self, byte_count):
        with self._lock:
            self._reserved_bytes = max(0, self._reserved_bytes - byte_count)

    @property
    def failure_code(self):
        with self._lock:
            return self._failure_code

    @property
    def stats(self):
        with self._lock:
            return dict(self._stats)

    @property
    def url(self):
        host, port = self._server.server_address
        return f"http://{host}:{port}/probe/{self._token}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
