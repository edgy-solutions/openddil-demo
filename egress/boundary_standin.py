"""A software stand-in for a one-way boundary device.

A one-way boundary (a data diode, or a guard that only ever ingests) accepts
records and manifests and can send nothing back: not a status line, not an
acknowledgement, not a refusal. Whatever sits on our side of it can never
learn from the boundary that a record arrived.

This stand-in exists so tests, and the second lab, can prove that nothing on
our side waits for, or records, an answer the boundary can never give. It has
two faces:

* `TopicStandin` reads the hand-off topic and keeps what arrives. It owns no
  producer, has no method that writes to any topic, and never commits on
  behalf of anyone else.
* `HttpStandin` is a local HTTP listener that reads a whole request and then
  writes nothing at all, holding the connection until the client gives up.

Stdlib only; the Kafka consumer is injected, the same seam `forwarder.py`
uses (only `.poll` and `.error` are called, so no `confluent_kafka` import).
"""
from __future__ import annotations

import json
import socket
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass(frozen=True)
class Arrived:
    key: bytes | None
    value: bytes
    partition: int
    offset: int


def _is_manifest(value: bytes) -> bool:
    try:
        body = json.loads(value.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    return isinstance(body, dict) and "manifest_version" in body


class TopicStandin:
    """The topic face. Read-only: it consumes and keeps, nothing more."""

    def __init__(self, consumer: Any, topic: str) -> None:
        self._consumer = consumer
        self.topic = topic
        self._arrived: list[Arrived] = []

    def poll_once(self, timeout: float) -> bool:
        """Poll once; keep the message if there is one. True when kept."""
        msg = self._consumer.poll(timeout)
        if msg is None or msg.error():
            return False
        self._arrived.append(Arrived(msg.key(), msg.value(), msg.partition(), msg.offset()))
        return True

    def drain(self, max_messages: int, timeout: float) -> int:
        """Poll until `max_messages` are kept or a poll comes back empty."""
        kept = 0
        while kept < max_messages and self.poll_once(timeout):
            kept += 1
        return kept

    def messages(self) -> list[Arrived]:
        return list(self._arrived)

    def records(self) -> list[Arrived]:
        return [m for m in self._arrived if not _is_manifest(m.value)]

    def manifests(self) -> list[Arrived]:
        return [m for m in self._arrived if _is_manifest(m.value)]


class _CountingWriter:
    """Wraps the handler's output stream so any byte sent back is counted."""

    def __init__(self, inner, counter) -> None:
        self._inner, self._counter = inner, counter

    def write(self, data) -> int:
        self._counter(len(data))
        return self._inner.write(data)

    def flush(self) -> None:
        self._inner.flush()

    def __getattr__(self, name):
        return getattr(self._inner, name)


class HttpStandin:
    """The HTTP face: a context manager around a loopback listener that reads
    each request body and answers with nothing."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._received: list[tuple[str, dict[str, str], bytes]] = []
        self._bytes_written = 0
        self._stop = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def handle(self) -> None:  # noqa: D401 - replaces the normal reply path
                self.wfile = _CountingWriter(self.wfile, outer._count)
                self.close_connection = True
                self.raw_requestline = self.rfile.readline(65537)
                if not self.raw_requestline or not self.parse_request():
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                ctype = self.headers.get("Content-Type")
                with outer._lock:
                    outer._received.append(
                        (self.path, {"content-type": ctype} if ctype else {}, body))
                # Say nothing. Hold the connection until the client closes it
                # or the stand-in stops.
                self.connection.settimeout(0.05)
                while not outer._stop.is_set():
                    try:
                        if self.connection.recv(1) == b"":
                            return
                    except socket.timeout:
                        continue
                    except OSError:
                        return

            def log_message(self, *args) -> None:  # silence the default stderr line
                pass

        self._handler = Handler

    def _count(self, n: int) -> None:
        with self._lock:
            self._bytes_written += n

    def __enter__(self) -> "HttpStandin":
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        assert self._server is not None and self._thread is not None
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}/ingest"

    @property
    def bytes_written(self) -> int:
        with self._lock:
            return self._bytes_written

    def received(self) -> list[tuple[str, dict[str, str], bytes]]:
        with self._lock:
            return list(self._received)
