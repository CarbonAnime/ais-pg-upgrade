"""Compatibility checks for the patch against 0f44c10 upstream behavior."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from aistudio_api.api import routes_openai as routes
from aistudio_api.api.app import app
from aistudio_api.api.dependencies import get_client
from aistudio_api.api.reply_cache import get_reply_cache
from aistudio_api.api.responses import to_gemini_parts
from aistudio_api.application import api_service_gemini as gemini
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.account_service import AccountService
from aistudio_api.application.anti_truncation import (
    TOOL_NAME,
    supports_full_reply,
    unwrap_response,
)
from aistudio_api.application.api_service_gemini import format_sse_event
from aistudio_api.config import settings
from aistudio_api.domain.errors import RegionNotSupportedError, RequestError
from aistudio_api.domain.models import (
    Candidate,
    CandidatePart,
    ModelOutput,
    ThoughtSignatureEvent,
)
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.gateway.client import AIStudioClient, PreparedRequest
from aistudio_api.infrastructure.gateway.session import GatewaySession, SessionContext


def _payload(parts: list[dict[str, object]]) -> dict[str, object]:
    return {
        "candidates": [
            {"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}
        ]
    }


def _response(parts: list[dict[str, object]]) -> StreamingResponse:
    async def upstream() -> AsyncGenerator[str, None]:
        yield "data: " + json.dumps(_payload(parts)) + "\n\n"

    return StreamingResponse(upstream())


@pytest.mark.parametrize(
    "media_part",
    [
        {
            "fileData": {
                "mimeType": "audio/wav",
                "fileUri": "https://example.test/audio",
            }
        },
        {"videoMetadata": {"fps": 24}},
    ],
)
def test_openai_nonstream_rejects_upstream_media_parts(media_part):
    with pytest.raises(HTTPException, match="generated media") as error:
        routes.gemini_response_to_openai(_payload([media_part]), model="gemini-4-argon")
    assert error.value.status_code == 501


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gemini-4-argon", "gemini-4-argon[防截断]"])
@pytest.mark.parametrize(
    "media_part",
    [
        {
            "fileData": {
                "mimeType": "image/png",
                "fileUri": "https://example.test/image",
            }
        },
        {"videoMetadata": {"fps": 24}},
    ],
)
async def test_openai_stream_rejects_media_parts_without_success_or_cache(
    monkeypatch, media_part, model
):
    save = AsyncMock()
    monkeypatch.setattr(routes, "_save_reply", save)
    output = "".join(
        [
            item
            async for item in routes._openai_stream_events(
                _response([{"text": "partial"}, media_part]),
                model=model,
                include_usage=False,
                cache_owner="test",
            )
        ]
    )
    assert '"error":' in output
    assert "unsupported" in output.lower()
    assert '"finish_reason":"stop"' not in output
    assert output.count("data: [DONE]") == 1
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_reply_nonstream_mixed_video_metadata_cannot_cache(monkeypatch):
    save = AsyncMock()
    monkeypatch.setattr(routes, "_save_reply", save)
    monkeypatch.setattr(
        routes,
        "handle_gemini_generate_content",
        AsyncMock(
            return_value=_payload(
                [
                    {
                        "functionCall": {
                            "name": "aistudio_full_reply",
                            "args": {"content": "complete"},
                        }
                    },
                    {"videoMetadata": {"fps": 24}},
                ]
            )
        ),
    )
    request = routes.OpenAIChatCompletionRequest(
        model="gemini-4-argon[防截断]",
        messages=[{"role": "user", "content": "hello"}],
    )
    with pytest.raises(
        HTTPException, match="unsupported content outside function envelope"
    ):
        await routes._complete_openai_response(
            request,
            routes.openai_request_to_gemini(request),
            MagicMock(spec=routes.AIStudioClient),
            cache_owner="test",
        )
    save.assert_not_awaited()


@pytest.mark.parametrize("function_envelope", [False, True])
@pytest.mark.parametrize(
    "media_part",
    [
        CandidatePart(
            kind="file_data",
            payload={"mimeType": "audio/wav", "fileUri": "https://example.test/audio"},
        ),
        CandidatePart(kind="video_metadata", payload={"fps": 24}),
    ],
)
def test_full_reply_rejects_media_among_otherwise_complete_parts(
    media_part, function_envelope
):
    answer = (
        CandidatePart(
            kind="function_call",
            payload={"name": "aistudio_full_reply", "args": {"content": "complete"}},
        )
        if function_envelope
        else CandidatePart(kind="text", text="complete")
    )
    parts = to_gemini_parts([answer, media_part])
    with pytest.raises(
        HTTPException, match="unsupported content outside function envelope"
    ):
        unwrap_response(
            _payload(
                [part.model_dump(mode="json", exclude_none=True) for part in parts]
            )
        )


def test_full_reply_accepts_complete_envelope_with_safe_standalone_signature():
    result = routes.gemini_response_to_openai(
        _payload(
            [
                {"thoughtSignature": "standalone"},
                {
                    "functionCall": {
                        "name": "aistudio_full_reply",
                        "args": {"content": "complete"},
                    },
                },
            ]
        ),
        model="gemini-4-argon[防截断]",
    )
    choices = result["choices"]
    assert isinstance(choices, list)
    assert choices[0]["message"]["content"] == "complete"
    assert choices[0]["finish_reason"] == "stop"


def test_openai_nonstream_keeps_ordered_text_and_call_signature_affinity():
    parts = to_gemini_parts(
        [
            CandidatePart(kind="thinking", text="private", thought=True),
            CandidatePart(kind="text", text="literal <thought>quoted</thought> "),
            CandidatePart(kind="standalone_signature", thought_signature="standalone"),
            CandidatePart(
                kind="function_call",
                thought_signature="call-sig",
                payload={
                    "name": "weather",
                    "call_id": "call_compat",
                    "args": {"city": "Paris"},
                },
            ),
            CandidatePart(kind="text", text="after"),
        ]
    )
    result = routes.gemini_response_to_openai(
        _payload([part.model_dump(mode="json", exclude_none=True) for part in parts]),
        model="gemini-4-argon",
    )
    choices = result["choices"]
    assert isinstance(choices, list)
    choice = choices[0]
    assert choice["message"]["content"] == "literal <thought>quoted</thought> after"
    call = choice["message"]["tool_calls"][0]
    assert routes._decode_tool_call_id(call["id"], use_cached_signature=False) == (
        "call_compat",
        "call-sig",
    )
    assert choice["finish_reason"] == "tool_calls"


@pytest.mark.asyncio
async def test_openai_stream_keeps_call_signature_distinct_from_standalone(monkeypatch):
    monkeypatch.setattr(routes, "_TOOL_CALL_SIGNATURES", routes.OrderedDict())

    async def upstream() -> AsyncGenerator[str, None]:
        for event_type, value in (
            (
                "thought_signature",
                ThoughtSignatureEvent("thought", standalone=True, thought=True),
            ),
            ("thought_signature", ThoughtSignatureEvent("standalone", standalone=True)),
            (
                "candidate_part",
                CandidatePart(
                    kind="function_call",
                    thought_signature="call-sig",
                    payload={
                        "name": "weather",
                        "call_id": "call_stream_compat",
                        "args": {},
                    },
                ),
            ),
        ):
            event = format_sse_event(event_type, value)
            assert event is not None
            yield event
        yield "data: " + json.dumps(_payload([])) + "\n\n"

    chunks = [
        json.loads(line[6:])
        async for event in routes._openai_stream_events(
            StreamingResponse(upstream()), model="gemini-4-argon", include_usage=False
        )
        for line in event.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    calls = [
        call
        for chunk in chunks
        for choice in chunk.get("choices", [])
        for call in choice["delta"].get("tool_calls", [])
    ]
    assert len(calls) == 1
    assert routes._decode_tool_call_id(calls[0]["id"], use_cached_signature=False) == (
        "call_stream_compat",
        "call-sig",
    )
    assert routes._TOOL_CALL_SIGNATURES == {"call_stream_compat": "call-sig"}


@pytest.mark.asyncio
async def test_openai_incomplete_upstream_error_cannot_cache_partial_reply(monkeypatch):
    save = AsyncMock()
    monkeypatch.setattr(routes, "_save_reply", save)

    async def upstream() -> AsyncGenerator[str, None]:
        event = format_sse_event("body", "partial")
        assert event is not None
        yield event
        yield 'data: {"error":{"code":502,"message":"incomplete response"}}\n\n'

    output = "".join(
        [
            event
            async for event in routes._openai_stream_events(
                StreamingResponse(upstream()),
                model="gemini-4-argon",
                include_usage=False,
                cache_owner="test",
            )
        ]
    )
    assert '"content":"partial"' in output
    assert '"code":502' in output
    assert '"finish_reason":"stop"' not in output
    save.assert_not_awaited()


@pytest.mark.parametrize(
    "finish",
    ["SAFETY", "PROHIBITED_CONTENT", "MAX_TOKENS", "FINISH_REASON_UNSPECIFIED"],
)
def test_full_reply_rejects_incomplete_or_blocked_ordered_parts(finish):
    parts = to_gemini_parts(
        [
            CandidatePart(kind="standalone_signature", thought_signature="unrelated"),
            CandidatePart(
                kind="function_call",
                payload={"name": "aistudio_full_reply", "args": {"content": "partial"}},
            ),
        ]
    )
    payload = _payload(
        [part.model_dump(mode="json", exclude_none=True) for part in parts]
    )
    candidates = payload["candidates"]
    assert isinstance(candidates, list)
    candidates[0]["finishReason"] = finish
    with pytest.raises(HTTPException, match="generation did not complete"):
        unwrap_response(payload)


@pytest.mark.parametrize(
    "model", ["gemini-4-argon-image", "gemini-4-audio", "gemini-4-video"]
)
def test_new_media_models_do_not_gain_full_reply_aliases(model):
    assert not supports_full_reply(model)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gemini-4-argon", "gemini-4-argon[防截断]"])
@pytest.mark.parametrize("stream", [False, True])
async def test_openai_routes_preserve_region_restriction_without_disabling_account(
    tmp_path, monkeypatch: pytest.MonkeyPatch, model: str, stream: bool
):
    from aistudio_api.application import account_orchestrator

    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "web_password", "admin-test-password")
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret"}))
    await get_reply_cache().configure(2)
    store = AccountStore(accounts_dir=tmp_path / "accounts_openai_region")
    service = AccountService(store)
    acc1 = service.save_account_from_cookies(
        name="Acc 1",
        email="a1@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "sid1"}]},
        cookie_id="cid_1",
        tier="Pro",
    )
    service.save_account_from_cookies(
        name="Acc 2",
        email="a2@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "sid2"}]},
        cookie_id="cid_2",
        tier="Pro",
    )
    session = GatewaySession()
    await service.activate_account(acc1.id, session)
    rotator = AccountRotator(store)

    client = MagicMock(spec=AIStudioClient)
    client.session = session
    client.prepare_request = AsyncMock(
        side_effect=RegionNotSupportedError(
            "当前出口节点地区不受 AI Studio 支持: available-regions"
        )
    )

    monkeypatch.setattr(gemini.runtime_state, "account_service", service)
    monkeypatch.setattr(gemini.runtime_state, "rotator", rotator)
    monkeypatch.setattr(gemini.runtime_state, "client", client)
    monkeypatch.setattr(account_orchestrator, "_last_switch_time", 0.0)
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: client)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http_client:
            resp = await http_client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer secret"},
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "hello"}],
                    "stream": stream,
                },
            )
    finally:
        app.dependency_overrides.pop(get_client, None)
    if stream:
        assert resp.status_code == 200
        assert '"code":403' in resp.text
        assert "data: [DONE]" in resp.text
    else:
        assert resp.status_code == 403
        assert resp.json()["error"]["type"] == "region_not_supported"

    assert client.prepare_request.await_count == 1
    reloaded = service.get_account(acc1.id)
    assert reloaded is not None and reloaded.enabled is True
    stats = rotator.get_account_stats(acc1.id)
    assert stats is not None and stats.auth_errors == 0 and not stats.session_expired
    assert (await get_reply_cache().status())["entries"] == []


@pytest.mark.asyncio
async def test_openai_nonstream_preserves_429_retry_after_header_via_http(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret"}))
    monkeypatch.setattr(
        routes,
        "handle_gemini_generate_content",
        AsyncMock(
            side_effect=HTTPException(
                429,
                detail={
                    "message": "Rate limit exceeded",
                    "type": "rate_limit_exceeded",
                },
                headers={"Retry-After": "37"},
            )
        ),
    )
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: object())
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http_client:
            resp = await http_client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer secret"},
                json={
                    "model": "gemini-4-argon",
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
    finally:
        app.dependency_overrides.pop(get_client, None)
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "37"
    assert resp.json()["error"]["type"] == "rate_limit_exceeded"


@pytest.mark.asyncio
async def test_openai_stream_late_bare_timeout_emits_structured_502_error(
    monkeypatch: pytest.MonkeyPatch,
):
    save = AsyncMock()
    monkeypatch.setattr(routes, "_save_reply", save)

    async def upstream() -> AsyncGenerator[str, None]:
        event = format_sse_event("body", "partial")
        assert event is not None
        yield event
        raise TimeoutError

    chunks = [
        chunk
        async for chunk in routes._openai_stream_events(
            StreamingResponse(upstream()),
            model="gemini-4-argon",
            include_usage=False,
            cache_owner="test",
        )
    ]
    error_frames = [
        json.loads(line[6:])
        for chunk in chunks
        for line in chunk.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert error_frames[-1] == {
        "error": {
            "message": "Request failed",
            "type": "server_error",
            "param": None,
            "code": 502,
        }
    }
    assert chunks[-1] == "data: [DONE]\n\n"
    save.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_openai_full_reply_503_failover_recovers_end_to_end(
    tmp_path, monkeypatch: pytest.MonkeyPatch, stream: bool
):
    from aistudio_api.application import account_orchestrator

    store = AccountStore(accounts_dir=tmp_path / "accounts_openai_503")
    service = AccountService(store)
    acc1 = service.save_account_from_cookies(
        name="Acc 1",
        email="a1@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "sid1"}]},
        cookie_id="cid_1",
        tier="Pro",
    )
    service.save_account_from_cookies(
        name="Acc 2",
        email="a2@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "sid2"}]},
        cookie_id="cid_2",
        tier="Pro",
    )
    session = GatewaySession()
    await service.activate_account(acc1.id, session)
    rotator = AccountRotator(store)

    client = MagicMock(spec=AIStudioClient)
    client.session = session

    async def prepare_side_effect(**kwargs: object) -> PreparedRequest:
        ctx = kwargs.get("ctx")
        assert isinstance(ctx, SessionContext)
        return PreparedRequest(
            url="https://example.test/rpc", headers={}, body="[]", ctx=ctx
        )

    client.prepare_request = AsyncMock(side_effect=prepare_side_effect)
    client.generate_content = AsyncMock(
        side_effect=[
            RequestError(503, "Service temporarily overloaded"),
            ModelOutput(
                candidates=[
                    Candidate(
                        finish_reason=1,
                        parts=[
                            CandidatePart(
                                kind="function_call",
                                payload={
                                    "name": TOOL_NAME,
                                    "args": {"content": "recovered via failover"},
                                },
                            )
                        ],
                    )
                ]
            ),
        ]
    )

    monkeypatch.setattr(gemini.runtime_state, "account_service", service)
    monkeypatch.setattr(gemini.runtime_state, "rotator", rotator)
    monkeypatch.setattr(gemini.runtime_state, "client", client)
    monkeypatch.setattr(account_orchestrator, "_last_switch_time", 0.0)
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: client)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http_client:
            resp = await http_client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer secret"},
                json={
                    "model": "gemini-4-argon[防截断]",
                    "messages": [{"role": "user", "content": "hello"}],
                    "stream": stream,
                },
            )
    finally:
        app.dependency_overrides.pop(get_client, None)
    assert resp.status_code == 200
    assert client.generate_content.await_count == 2
    if stream:
        assert "recovered via failover" in resp.text
        assert "data: [DONE]" in resp.text
    else:
        assert (
            resp.json()["choices"][0]["message"]["content"] == "recovered via failover"
        )
