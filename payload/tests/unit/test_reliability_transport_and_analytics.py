"""Unit tests for P1-5 transport reliability/observability and SSE tail disconnect fixes."""

from __future__ import annotations

import asyncio
import logging

import h2.config
import h2.connection
import h2.events
import httpcore
import httpx
import pytest
from httpcore._async.http2 import AsyncHTTP2Connection
from httpcore._backends.base import AsyncNetworkStream
from starlette.responses import StreamingResponse

from aistudio_api.api import analytics, analytics_middleware
from aistudio_api.api.analytics import RequestRecord
from aistudio_api.api.analytics_middleware import (
    RequestAnalyticsMiddleware,
    _StreamObserver,
)
from aistudio_api.domain.errors import TransportError
from aistudio_api.infrastructure.gateway import transport
from aistudio_api.infrastructure.gateway.transport import (
    HTTPStreamTransport,
    _format_h2_goaway_error,
    _redact_proxy_url,
)
from aistudio_api.infrastructure.utils.request_diagnostics import request_diagnostic_id


class _H2GoawayPeer(AsyncNetworkStream):
    """Minimal in-memory HTTP/2 server that responds with a GOAWAY frame."""

    def __init__(self, error_code: int, additional_data: bytes) -> None:
        self.server = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False)
        )
        self.server.initiate_connection()
        self.incoming: asyncio.Queue[bytes] = asyncio.Queue()
        self.incoming.put_nowait(self.server.data_to_send())
        self.error_code = error_code
        self.additional_data = additional_data
        self.goaway_scheduled = False

    def _send_goaway(self) -> None:
        self.server.close_connection(
            error_code=self.error_code,
            additional_data=self.additional_data,
        )
        data = self.server.data_to_send()
        if data:
            self.incoming.put_nowait(data)

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        try:
            return await asyncio.wait_for(self.incoming.get(), timeout)
        except TimeoutError as exc:
            raise httpcore.ReadTimeout from exc

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if self.goaway_scheduled:
            return
        for event in self.server.receive_data(buffer):
            if (
                isinstance(event, h2.events.RequestReceived)
                and not self.goaway_scheduled
            ):
                self.goaway_scheduled = True
                asyncio.get_running_loop().call_later(0.01, self._send_goaway)
        data = self.server.data_to_send()
        if data:
            self.incoming.put_nowait(data)

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_transport_get_client_sets_keepalive_expiry_20_seconds() -> None:
    http_transport = HTTPStreamTransport(proxy_url=None)
    client = await http_transport._get_client()
    try:
        pool = client._transport._pool  # type: ignore[attr-defined]
        assert pool._keepalive_expiry == 20.0
    finally:
        await http_transport.close()


@pytest.mark.parametrize(
    ("proxy_url", "expected"),
    [
        (None, "none"),
        ("", "none"),
        ("   ", "none"),
        (
            "http://user:secret@hub.litport.net:31337",
            "http://***@hub.litport.net:31337",
        ),
        ("socks5://u:p@[::1]:1080", "socks5://***@[::1]:1080"),
        ("user:secret@hub.litport.net:31337", "***@hub.litport.net:31337"),
        ("u:p@[::1]:1080", "***@[::1]:1080"),
        ("http://127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("http://user:p@ss@hub.litport.net:31337", "http://***@hub.litport.net:31337"),
        ("http://user:secret@[::1", "http://***@[::1"),
        ("://user:secret@hub.litport.net:31337", "://***@hub.litport.net:31337"),
        ("http://127.0.0.1:7890/path?q=a@b", "http://127.0.0.1:7890/path?q=a@b"),
        ("not-a-url", "not-a-url"),
    ],
)
def test_redact_proxy_url(proxy_url: str | None, expected: str) -> None:
    assert _redact_proxy_url(proxy_url) == expected


@pytest.mark.asyncio
async def test_send_request_and_streaming_logs_never_leak_proxy_password(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="aistudio.transport")

    async def fail_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("upstream connect failed")

    t_req = HTTPStreamTransport(
        proxy_url="http://user:supersecret@hub.litport.net:31337"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
        t_req._client = client
        with pytest.raises(TransportError):
            await t_req.send_request(
                url="https://example.invalid/rpc",
                headers={},
                body="{}",
                cookies={},
            )

    req_logs = [
        rec.getMessage() for rec in caplog.records if rec.name == "aistudio.transport"
    ]
    assert req_logs
    assert any("http://***@hub.litport.net:31337" in msg for msg in req_logs)
    assert all("supersecret" not in msg for msg in req_logs)

    caplog.clear()
    t_stream = HTTPStreamTransport(proxy_url="socks5://u:streamsecret@[::1]:1080")
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
        t_stream._client = client
        items = [
            item
            async for item in t_stream.send_streaming_request(
                url="https://example.invalid/stream",
                headers={},
                body="{}",
                cookies={},
            )
        ]

    assert len(items) == 1
    assert items[0][0] == "error"
    stream_logs = [
        rec.getMessage() for rec in caplog.records if rec.name == "aistudio.transport"
    ]
    assert stream_logs
    assert any("socks5://***@[::1]:1080" in msg for msg in stream_logs)
    assert all("streamsecret" not in msg for msg in stream_logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_code", "additional_data", "expected"),
    [
        (11, b"too_many_pings", "HTTP/2 GOAWAY (error_code=11, detail=too_many_pings)"),
        (0, b"", "HTTP/2 GOAWAY (error_code=0)"),
    ],
)
async def test_h2_goaway_updates_keepalive_last_error(
    monkeypatch: pytest.MonkeyPatch,
    error_code: int,
    additional_data: bytes,
    expected: str,
) -> None:
    monkeypatch.setattr(transport, "_h2_last_error", None)
    transport._install_http2_ping_keepalive()

    peer = _H2GoawayPeer(error_code=error_code, additional_data=additional_data)
    request = httpcore.Request(
        "GET",
        "https://alkalimakersuite-pa.clients6.google.com/rpc",
        headers=[(b"host", b"alkalimakersuite-pa.clients6.google.com")],
        extensions={"timeout": {"read": 1.0, "write": 1.0}},
    )
    conn = AsyncHTTP2Connection(request.url.origin, peer)

    with pytest.raises((httpcore.RemoteProtocolError, httpcore.ConnectionNotAvailable)):
        await conn.handle_async_request(request)

    assert transport.get_upstream_keepalive_status()["last_error"] == expected


def test_format_h2_goaway_error_sanitizes_and_caps_detail() -> None:
    event = h2.events.ConnectionTerminated()
    event.error_code = 11
    event.additional_data = b"\xff\x00\r\n\x1b" + b"a" * 80
    formatted = _format_h2_goaway_error(event)
    assert formatted.startswith("HTTP/2 GOAWAY (error_code=11, detail=")
    detail = formatted.removeprefix(
        "HTTP/2 GOAWAY (error_code=11, detail="
    ).removesuffix(")")
    assert len(detail) == 64
    assert all(ch.isprintable() for ch in detail)


def test_stream_observer_done_seen_tracking() -> None:
    record = RequestRecord(stream=True)
    observer = _StreamObserver(record)
    assert observer.done_seen is False

    observer.feed(
        b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
    )
    assert observer.done_seen is False
    assert record.ttft_ms is not None

    observer.feed(b'data: {"choices":[{"delta":{},"finish_reason":""}]}\n\n')
    assert observer.done_seen is False

    observer.feed(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n')
    assert observer.done_seen is True

    gemini_record = RequestRecord(stream=True)
    gemini_observer = _StreamObserver(gemini_record)
    gemini_observer.feed(
        b'data: {"candidates":[{"content":{"parts":[{"text":"part"}]}}]}\n\n'
    )
    assert gemini_observer.done_seen is False
    gemini_observer.feed(
        b'data: {"candidates":[{"content":{"parts":[{"text":"!"}]},"finishReason":"STOP"}]}\n\n'
    )
    assert gemini_observer.done_seen is True
    assert gemini_record.ttft_ms is not None

    done_observer = _StreamObserver(RequestRecord(stream=True))
    done_observer.feed(b"data: [DONE]\n\n")
    assert done_observer.done_seen is True
    assert done_observer.error_seen is False

    error_observer = _StreamObserver(RequestRecord(stream=True))
    error_observer.feed(
        b'data: {"error":{"code":500,"message":"boom"},"choices":[{"finish_reason":"stop"}]}\n\n'
    )
    assert error_observer.error_seen is True
    assert error_observer.done_seen is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "chunks"),
    [
        (
            "/v1/chat/completions",
            [
                b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
                b"data: [DONE]\n\n",
            ],
        ),
        (
            "/v1/chat/completions",
            [
                b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
            ],
        ),
        (
            "/v1beta/models/gemini-test:streamGenerateContent",
            [
                b'data: {"candidates":[{"content":{"parts":[{"text":"hello"}]},"finishReason":"STOP"}]}\n\n',
            ],
        ),
    ],
)
async def test_sse_tail_http_disconnect_before_final_frame_records_success(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    chunks: list[bytes],
) -> None:
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))
    events: list[dict[str, object]] = []

    def capture(event: str, **fields: object) -> None:
        events.append(
            {"event": event, "request_id": request_diagnostic_id.get(), **fields}
        )

    monkeypatch.setattr(analytics_middleware, "log_request_event", capture)

    tail_frame_started = asyncio.Event()
    received_request = False

    async def receive() -> dict[str, object]:
        nonlocal received_request
        if not received_request:
            received_request = True
            return {
                "type": "http.request",
                "body": b'{"model":"test","stream":true}',
                "more_body": False,
            }
        await tail_frame_started.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.body" and not message.get(
            "more_body", False
        ):
            # Simulate client closing connection right after terminal SSE payload,
            # before ASGI finishes sending the trailing empty more_body=False frame.
            tail_frame_started.set()
            await asyncio.sleep(0.05)

    async def app(scope, app_receive, app_send) -> None:
        async def body():
            for chunk in chunks:
                yield chunk

        await StreamingResponse(body(), media_type="text/event-stream")(
            scope, app_receive, app_send
        )

    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "asgi": {"spec_version": "2.0"},
    }
    await RequestAnalyticsMiddleware(app)(scope, receive, send)  # type: ignore[arg-type]

    row = httpx.Response(200, json=analytics.get_analytics_store().query()).json()[
        "requests"
    ]["items"][0]
    assert row["status"] == "success"
    assert row["status_code"] == 200
    final_event = events[-1]
    assert final_event["event"] == "request_end"
    assert final_event["http_disconnect_observed"] is True
    assert final_event["response_complete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "partial_chunk"),
    [
        (
            "/v1/chat/completions",
            b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n',
        ),
        (
            "/v1beta/models/gemini-test:streamGenerateContent",
            b'data: {"candidates":[{"content":{"parts":[{"text":"partial"}]}}]}\n\n',
        ),
    ],
)
async def test_sse_midstream_http_disconnect_still_records_cancelled(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    partial_chunk: bytes,
) -> None:
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))

    partial_sent = asyncio.Event()
    received_request = False

    async def receive() -> dict[str, object]:
        nonlocal received_request
        if not received_request:
            received_request = True
            return {
                "type": "http.request",
                "body": b'{"model":"test","stream":true}',
                "more_body": False,
            }
        await partial_sent.wait()
        return {"type": "http.disconnect"}

    async def send(_message: dict[str, object]) -> None:
        return None

    async def app(scope, app_receive, app_send) -> None:
        async def body():
            yield partial_chunk
            partial_sent.set()
            await asyncio.sleep(1.0)

        await StreamingResponse(body(), media_type="text/event-stream")(
            scope, app_receive, app_send
        )

    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "asgi": {"spec_version": "2.0"},
    }
    await RequestAnalyticsMiddleware(app)(scope, receive, send)  # type: ignore[arg-type]

    row = httpx.Response(200, json=analytics.get_analytics_store().query()).json()[
        "requests"
    ]["items"][0]
    assert row["status"] == "cancelled"
