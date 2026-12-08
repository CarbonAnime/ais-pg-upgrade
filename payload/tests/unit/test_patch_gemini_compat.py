"""Exercise the patch's full-reply path against upstream 0f44c10 contracts."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from aistudio_api.api.response_models import GeminiGenerateContentResponse
from aistudio_api.api.schemas import (
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiGenerationConfig,
    GeminiPart,
    OpenAIChatCompletionRequest,
)
from aistudio_api.application import api_service_gemini as gemini
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.account_service import AccountService
from aistudio_api.application.anti_truncation import (
    TOOL_NAME,
    unwrap_response,
    unwrap_stream,
    wrap_request,
)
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


@pytest.fixture
def prepared_client(monkeypatch):
    monkeypatch.setattr(gemini, "ensure_active_account", AsyncMock())
    monkeypatch.setattr(gemini.runtime_state, "account_service", None)
    monkeypatch.setattr(gemini.runtime_state, "rotator", None)
    monkeypatch.setattr(gemini.runtime_state, "record", MagicMock())
    client = MagicMock(spec=AIStudioClient)
    client.prepare_request = AsyncMock(
        return_value=PreparedRequest(
            url="https://example.test/rpc", headers={}, body="[]", ctx=SessionContext()
        )
    )
    return client


def request():
    return wrap_request(
        GeminiGenerateContentRequest(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="hello")])]
        )
    )


async def response_chunks(response: StreamingResponse) -> list[str]:
    return [
        chunk if isinstance(chunk, str) else bytes(chunk).decode()
        async for chunk in response.body_iterator
    ]


def test_upstream_generation_validation_and_openai_schema_coexist():
    for invalid in (0, -1, 65537, True, "100", 1.5):
        with pytest.raises(ValidationError):
            GeminiGenerationConfig.model_validate({"maxOutputTokens": invalid})
    assert GeminiGenerationConfig(maxOutputTokens=65536).maxOutputTokens == 65536
    assert (
        GeminiGenerateContentRequest.model_validate(
            {"contents": [], "cached_content": "cachedContents/example"}
        ).cachedContent
        == "cachedContents/example"
    )
    assert OpenAIChatCompletionRequest(model="gemini-4-argon", messages=[]).model
    with pytest.raises(ValidationError):
        OpenAIChatCompletionRequest.model_validate(
            {"model": "gemini-4-argon", "messages": [], "unknown_parameter": True}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gemini-3.7-flash", "gemini-4-argon"])
@pytest.mark.parametrize("finish_reason", [None, 0, 22, 999, True])
async def test_full_reply_nonstream_rejects_nonterminal_result(
    prepared_client, model, finish_reason
):
    prepared_client.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[Candidate(text="incomplete", finish_reason=finish_reason)]
        )
    )
    with pytest.raises(HTTPException) as error:
        await gemini.handle_gemini_generate_content(
            model, request(), prepared_client, stream=False, require_finish_reason=True
        )
    assert error.value.status_code == 502
    assert "real finish reason" in str(error.value.detail)
    assert prepared_client.generate_content.await_count == 1
    assert prepared_client.prepare_request.return_value.require_finish_reason is True
    assert isinstance(gemini.runtime_state.record, MagicMock)
    gemini.runtime_state.record.assert_not_called()


@pytest.mark.asyncio
async def test_full_reply_nonstream_preserves_ordered_parts_and_literal_tags(
    prepared_client,
):
    answer = "First paragraph.\n\n<think>literal user-facing markup</think>"
    prepared_client.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[
                Candidate(
                    finish_reason=1,
                    parts=[
                        CandidatePart(
                            kind="thinking",
                            text="reasoning",
                            thought=True,
                            has_text=True,
                        ),
                        CandidatePart(kind="text", text="prefix: ", has_text=True),
                        CandidatePart(
                            kind="function_call",
                            thought_signature="tool-signature",
                            payload={"name": TOOL_NAME, "args": {"content": answer}},
                        ),
                        CandidatePart(kind="text", text=" suffix", has_text=True),
                    ],
                )
            ]
        )
    )
    response = await gemini.handle_gemini_generate_content(
        "gemini-4-argon",
        request(),
        prepared_client,
        stream=False,
        require_finish_reason=True,
    )
    assert isinstance(response, GeminiGenerateContentResponse)
    payload = response.model_dump(mode="json", exclude_none=True)
    parts = payload["candidates"][0]["content"]["parts"]
    assert parts[0] == {"text": "reasoning", "thought": True}
    assert parts[1] == {"text": "prefix: "}
    assert parts[2]["thoughtSignature"] == "tool-signature"
    assert parts[3] == {"text": " suffix"}
    unwrapped = GeminiGenerateContentResponse.model_validate(unwrap_response(payload))
    assert [
        part.model_dump(exclude_none=True)
        for part in unwrapped.candidates[0].content.parts
    ] == [{"text": "prefix: " + answer + " suffix"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", [None, 0, 22, "0", "22", "UNKNOWN", True])
async def test_full_reply_stream_never_synthesizes_success_for_nonterminal_result(
    prepared_client, finish_reason
):
    async def upstream(**_kwargs):
        yield "body", "incomplete"
        if finish_reason is not None:
            yield "finish_reason", finish_reason

    prepared_client.stream_generate_content = MagicMock(side_effect=upstream)
    response = await gemini.handle_gemini_generate_content(
        "gemini-4-argon",
        request(),
        prepared_client,
        stream=True,
        require_finish_reason=True,
    )
    assert isinstance(response, StreamingResponse)
    payloads = [json.loads(chunk[6:]) for chunk in await response_chunks(response)]
    assert payloads[-1]["error"]["code"] == 502
    assert "real finish reason" in payloads[-1]["error"]["message"]
    assert all(
        "finishReason" not in candidate
        for payload in payloads
        for candidate in payload.get("candidates", [])
    )
    assert prepared_client.prepare_request.return_value.require_finish_reason is True
    assert isinstance(gemini.runtime_state.record, MagicMock)
    gemini.runtime_state.record.assert_not_called()


@pytest.mark.asyncio
async def test_full_reply_stream_keeps_upstream_signature_affinity(prepared_client):
    answer = "Complete <think>literal tags</think> answer."

    async def upstream(**_kwargs):
        yield (
            "thought_signature",
            ThoughtSignatureEvent(
                "reasoning-carrier",
                standalone=True,
                thought=True,
                empty_text_carrier=True,
            ),
        )
        yield (
            "candidate_part",
            CandidatePart(
                kind="function_call",
                thought_signature="own-tool-signature",
                payload={"name": TOOL_NAME, "args": {"content": answer}},
            ),
        )
        yield "finish_reason", "STOP"

    prepared_client.stream_generate_content = MagicMock(side_effect=upstream)
    response = await gemini.handle_gemini_generate_content(
        "gemini-4-argon",
        request(),
        prepared_client,
        stream=True,
        require_finish_reason=True,
    )
    assert isinstance(response, StreamingResponse)
    chunks = await response_chunks(response)
    payloads = [json.loads(chunk[6:]) for chunk in chunks]
    parts = [
        part
        for payload in payloads
        for candidate in payload.get("candidates", [])
        for part in candidate.get("content", {}).get("parts", [])
    ]
    assert parts[0] == {
        "text": "",
        "thought": True,
        "thoughtSignature": "reasoning-carrier",
    }
    assert parts[1]["functionCall"]["name"] == TOOL_NAME
    assert parts[1]["thoughtSignature"] == "own-tool-signature"
    assert payloads[-1]["candidates"][0]["finishReason"] == "STOP"

    async def replay():
        for chunk in chunks:
            yield chunk

    unwrapped = [json.loads(chunk[6:]) async for chunk in unwrap_stream(replay())]
    assert unwrapped[0]["candidates"][0]["content"]["parts"] == [{"text": answer}]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_full_reply_region_restriction_never_disables_accounts_or_penalizes_auth(
    tmp_path, monkeypatch: pytest.MonkeyPatch, stream: bool
):
    from aistudio_api.application import account_orchestrator

    store = AccountStore(accounts_dir=tmp_path / "accounts_region_full_reply")
    service = AccountService(store)
    acc1 = service.save_account_from_cookies(
        name="Acc 1",
        email="a1@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "sid1"}]},
        cookie_id="cid_1",
        tier="Pro",
    )
    acc2 = service.save_account_from_cookies(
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

    if stream:
        resp = await gemini.handle_gemini_generate_content(
            "gemini-4-argon", request(), client, stream=True, require_finish_reason=True
        )
        assert isinstance(resp, StreamingResponse)
        payloads = [json.loads(chunk[6:]) for chunk in await response_chunks(resp)]
        assert payloads[-1]["error"]["code"] == 403
    else:
        with pytest.raises(HTTPException) as exc_info:
            await gemini.handle_gemini_generate_content(
                "gemini-4-argon",
                request(),
                client,
                stream=False,
                require_finish_reason=True,
            )
        assert exc_info.value.status_code == 403

    assert client.prepare_request.await_count == 1
    r1 = service.get_account(acc1.id)
    r2 = service.get_account(acc2.id)
    assert r1 is not None and r1.enabled is True
    assert r2 is not None and r2.enabled is True
    st1 = rotator.get_account_stats(acc1.id)
    assert st1 is not None and st1.auth_errors == 0 and not st1.session_expired


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_full_reply_transient_503_and_bare_timeout_failover_recovers(
    tmp_path, monkeypatch: pytest.MonkeyPatch, stream: bool
):
    from aistudio_api.application import account_orchestrator

    store = AccountStore(accounts_dir=tmp_path / "accounts_503_full_reply")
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
    attempts = 0
    if stream:

        async def stream_side_effect(**_kwargs: object):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RequestError(503, "Service temporarily overloaded")
            if attempts == 2:
                raise TimeoutError
            yield (
                "candidate_part",
                CandidatePart(
                    kind="function_call",
                    payload={
                        "name": TOOL_NAME,
                        "args": {"content": "recovered full reply"},
                    },
                ),
            )
            yield "finish_reason", "STOP"

        client.stream_generate_content = MagicMock(side_effect=stream_side_effect)
    else:
        client.generate_content = AsyncMock(
            side_effect=[
                RequestError(503, "Service temporarily overloaded"),
                TimeoutError(),
                ModelOutput(
                    candidates=[
                        Candidate(
                            finish_reason=1,
                            parts=[
                                CandidatePart(
                                    kind="function_call",
                                    payload={
                                        "name": TOOL_NAME,
                                        "args": {"content": "recovered full reply"},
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

    res = await gemini.handle_gemini_generate_content(
        "gemini-4-argon",
        request(),
        client,
        stream=stream,
        require_finish_reason=True,
    )
    if stream:
        assert isinstance(res, StreamingResponse)
        chunks = await response_chunks(res)

        async def replay():
            for chunk in chunks:
                yield chunk

        unwrapped = [json.loads(chunk[6:]) async for chunk in unwrap_stream(replay())]
        assert unwrapped[0]["candidates"][0]["content"]["parts"] == [
            {"text": "recovered full reply"}
        ]
        assert attempts == 3
    else:
        assert isinstance(res, GeminiGenerateContentResponse)
        unwrapped = GeminiGenerateContentResponse.model_validate(
            unwrap_response(res.model_dump(mode="json", exclude_none=True))
        )
        assert [
            part.model_dump(exclude_none=True)
            for part in unwrapped.candidates[0].content.parts
        ] == [{"text": "recovered full reply"}]
        assert client.generate_content.await_count == 3


@pytest.mark.asyncio
async def test_keepalive_propagates_upstream_timeout_error_instead_of_looping():
    async def upstream():
        yield ("body", "ok")
        raise TimeoutError

    emitted: list[tuple[str, object | None]] = []
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(1.0):
            async for event in gemini._iter_events_with_keepalive(
                upstream(), interval=0.02
            ):
                emitted.append(event)
                if len(emitted) > 5:
                    raise AssertionError("keepalive looped on completed TimeoutError")
    assert emitted == [("body", "ok")]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_ensure_active_account_429_preserves_status_and_headers_in_full_reply(
    prepared_client, monkeypatch: pytest.MonkeyPatch, stream: bool
):
    monkeypatch.setattr(
        gemini,
        "ensure_active_account",
        AsyncMock(
            side_effect=HTTPException(
                429,
                detail={
                    "message": "all accounts cooling",
                    "type": "rate_limit_exceeded",
                },
                headers={"Retry-After": "42"},
            )
        ),
    )
    if stream:
        resp = await gemini.handle_gemini_generate_content(
            "gemini-4-argon",
            request(),
            prepared_client,
            stream=True,
            require_finish_reason=True,
        )
        assert isinstance(resp, StreamingResponse)
        payloads = [json.loads(chunk[6:]) for chunk in await response_chunks(resp)]
        assert payloads[-1]["error"]["code"] == 429
        assert payloads[-1]["error"]["message"] == "all accounts cooling"
    else:
        with pytest.raises(HTTPException) as exc_info:
            await gemini.handle_gemini_generate_content(
                "gemini-4-argon",
                request(),
                prepared_client,
                stream=False,
                require_finish_reason=True,
            )
        assert exc_info.value.status_code == 429
        assert exc_info.value.headers == {"Retry-After": "42"}
