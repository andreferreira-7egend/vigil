from __future__ import annotations

import hmac
import json
import re
import socket
import socketserver
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Any

from vigil.config import AppConfig, load_config, resolve_secret
from vigil.sources import PollEvent
from vigil.store import Store, StoredEvent
from vigil.timeutil import utc_now_iso

_MAX_FRAME = 262144
_MAX_HOPS = 8
_TIMEOUT = 4.0


def _frame(body: bytes, token: str) -> bytes:
    signature = hmac.digest(token.encode(), body, "sha256").hex() if token else "-"
    return b"VIGIL/1 " + signature.encode() + b" " + body + b"\n"


def _read_frame(conn: socket.socket, limit: int) -> bytes:
    deadline = time.monotonic() + _TIMEOUT
    data = bytearray()
    while len(data) < limit:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Vigil message timed out")
        conn.settimeout(remaining)
        chunk = conn.recv(min(65536, limit - len(data)))
        if not chunk:
            break
        data.extend(chunk)
        if b"\n" in chunk:
            if data.endswith(b"\n"):
                return bytes(data)
            break
    raise ValueError("Invalid or oversized Vigil message")


def _event(body: bytes, peer: str) -> PollEvent:
    data = json.loads(body.decode())
    if not isinstance(data, dict):
        raise ValueError("Invalid message")
    mid, text, hops = data.get("id"), data.get("text"), data.get("hops")
    sender, thread = data.get("sender"), data.get("thread")
    if (
        not isinstance(mid, str)
        or not re.fullmatch("[0-9a-f]{32}", mid)
        or not isinstance(text, str)
        or not text.strip()
        or not isinstance(sender, str)
        or len(sender) > 100
        or not isinstance(thread, str)
        or len(thread) > 256
        or type(hops) is not int
        or not 1 <= hops <= _MAX_HOPS
        or any(c in sender + thread for c in "\n\r\0")
    ):
        raise ValueError("Invalid message fields")
    sender = sender.strip() or peer
    thread = thread.strip() or mid
    return PollEvent(
        source="vigil",
        external_id=mid,
        event_type="message",
        title=text.strip().splitlines()[0][:160],
        author=sender,
        occurred_at=utc_now_iso(),
        conversation_key=f"vigil:{thread}",
        payload={"text": text, "sender": sender, "peer": peer, "thread": thread, "hops": hops},
    )


def send_message(
    config: AppConfig, settings: dict[str, Any], text: str, thread: str, event: StoredEvent
) -> str:
    host, port = settings["host"], settings["port"]
    token = resolve_secret(config, settings["token_name"]) if settings["token_name"] else ""
    hops = 1
    if not text.strip():
        raise ValueError("The rendered Vigil message is empty")
    thread = thread.strip()
    if event.source == "vigil":
        hops += int(event.payload.get("hops", 0))
        thread = thread or str(event.payload.get("thread") or "")
    if len(thread) > 256 or any(c in thread for c in "\n\r\0"):
        raise ValueError("Thread must be a single line up to 256 characters")
    if hops > _MAX_HOPS:
        raise ValueError(f"Vigil forwarding limit reached ({_MAX_HOPS} hops)")
    mid = uuid.uuid4().hex
    body = json.dumps(
        {
            "id": mid,
            "text": text,
            "sender": settings["sender"],
            "thread": thread,
            "hops": hops,
        },
        ensure_ascii=False,
    ).encode()
    frame = _frame(body, token)
    if len(frame) > _MAX_FRAME:
        raise ValueError("Vigil message exceeds 256 KiB")
    _event(body, host)
    try:
        with socket.create_connection((host, port), timeout=_TIMEOUT) as conn:
            conn.sendall(frame)
            response = _read_frame(conn, 256)
    except OSError as exc:
        raise RuntimeError(f"Cannot deliver to {host}:{port}: {exc}") from exc
    except ValueError as exc:
        raise RuntimeError(
            f"Unexpected response from {host}:{port}. Check the address and message port."
        ) from exc
    if not hmac.compare_digest(response, _frame(b"OK " + mid.encode(), token)):
        raise RuntimeError(f"Vigil at {host}:{port} did not confirm delivery. Check the token.")
    return mid


class _Handler(socketserver.BaseRequestHandler):
    server: _Receiver

    def handle(self) -> None:
        try:
            frame = _read_frame(self.request, _MAX_FRAME)
            reply = self.server.receive(frame, self.client_address[0])
        except (ValueError, RuntimeError, OSError, sqlite3.Error):
            reply = b"REJECTED\n"
        with suppress(OSError):
            self.request.sendall(reply)


class _Receiver(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        config: AppConfig,
        on_message: Callable[[], None],
        address: tuple[str, int] | None = None,
    ) -> None:
        self.config_path = config.config_path
        self.db_path = config.db_path
        self.on_message = on_message
        self.slots = threading.BoundedSemaphore(16)
        self.address = address or (config.vigil.host, config.vigil.port)
        if ":" in self.address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(self.address, _Handler)

    def verify_request(self, request: Any, client_address: Any) -> bool:
        return self.slots.acquire(blocking=False)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def receive(self, frame: bytes, peer: str) -> bytes:
        cfg = load_config(self.config_path)
        source = cfg.vigil
        if not source.enabled or (source.host, source.port) != self.address:
            raise ValueError("Receiver disabled")
        token = resolve_secret(cfg, "VIGIL_TOKEN") if source.require_token else ""
        body = frame[:-1].split(b" ", 2)[-1]
        if not hmac.compare_digest(_frame(body, token), frame):
            raise ValueError("Invalid message signature")
        event = _event(body, peer)
        with Store(self.db_path) as store:
            inserted, _ = store.record_events(
                [event],
                debounce_seconds=source.debounce_seconds,
                max_wait_seconds=source.max_wait_seconds,
            )
        if inserted:
            self.on_message()
        return _frame(b"OK " + event.external_id.encode(), token)


class MessageListener:
    def __init__(self, on_message: Callable[[], None]) -> None:
        self.on_message = on_message
        self.server: _Receiver | None = None
        self.error = ""

    def start(self, config: AppConfig) -> None:
        try:
            with self.configure(config):
                pass
        except ValueError as exc:
            self.error = str(exc)

    def errors(self, config: AppConfig) -> dict[str, str]:
        if not config.vigil.enabled:
            return {}
        if self.error:
            return {"vigil": self.error}
        if config.vigil.require_token:
            try:
                resolve_secret(config, "VIGIL_TOKEN")
            except RuntimeError as exc:
                return {"vigil": str(exc)}
        return {}

    def _serve(self, server: _Receiver) -> None:
        self.server = server
        threading.Thread(
            target=server.serve_forever,
            args=(0.1,),
            name="vigil-messages",
            daemon=True,
        ).start()

    @contextmanager
    def configure(self, config: AppConfig) -> Iterator[None]:
        source = config.vigil
        address = source.address() if source.enabled else None
        previous = self.server.address if self.server else None
        if address == previous:
            yield
            self.error = ""
            return
        rebound_previous = False
        replacement: _Receiver | None = None
        if address:
            try:
                replacement = _Receiver(config, self.on_message, address)
            except OSError as exc:
                if not previous or previous[1] != address[1]:
                    raise ValueError(
                        f"Cannot listen for Vigil messages on {address}: {exc}"
                    ) from exc
                self.close()
                try:
                    replacement = _Receiver(config, self.on_message, address)
                    rebound_previous = True
                except OSError as retry_exc:
                    with suppress(OSError):
                        self._serve(_Receiver(config, self.on_message, previous))
                    raise ValueError(
                        f"Cannot listen for Vigil messages on {address}: {retry_exc}"
                    ) from retry_exc
        try:
            yield
        except BaseException:
            if replacement:
                replacement.server_close()
            if rebound_previous and previous:
                with suppress(OSError):
                    self._serve(_Receiver(config, self.on_message, previous))
            raise
        self.close()
        self.error = ""
        if replacement:
            self._serve(replacement)

    def close(self) -> None:
        server, self.server = self.server, None
        if server:
            server.shutdown()
            server.server_close()
