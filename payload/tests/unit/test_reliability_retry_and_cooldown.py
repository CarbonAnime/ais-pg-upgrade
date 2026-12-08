"""Unit tests for single-account 5xx backoff/cap, 429 retry-after parsing, and pre-stream preflight."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from aistudio_api.api.app import app
from aistudio_api.api.dependencies import get_client
from aistudio_api.api.reply_cache import get_reply_cache
from aistudio_api.api.response_models import GeminiGenerateContentResponse
from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.application import (
    account_orchestrator,
    account_rotator as rotator_module,
    api_service_gemini as gemini,
)
from aistudio_api.application.account_orchestrator import (
    preflight_check_account_availability,
    try_switch_account,
)
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.account_service import AccountService
from aistudio_api.config import settings
from aistudio_api.domain.errors import RequestError, UsageLimitExceeded
from aistudio_api.domain.models import Candidate, ModelOutput
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.gateway.client import AIStudioClient, PreparedRequest
from aistudio_api.infrastructure.gateway.model_defaults import (
    get_configured_rotator_settings,
)
from aistudio_api.infrastructure.gateway.session import GatewaySession, SessionContext


async def _setup_accounts_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tiers: list[str],
    subdir: str = "accounts",
):
    store = AccountStore(accounts_dir=tmp_path / subdir)
    service = AccountService(store)
    accounts = []
    for idx, tier in enumerate(tiers):
        acc = service.save_account_from_cookies(
            name=f"Acc {idx}",
            email=f"acc{idx}@example.test",
            storage_state={"cookies": [{"name": "SID", "value": f"sid_{idx}"}]},
            cookie_id=f"cid_{idx}",
            tier=tier,
        )
        accounts.append(acc)
    session = GatewaySession()
    await service.activate_account(accounts[0].id, session)
    rotator = AccountRotator(store)

    client = MagicMock(spec=AIStudioClient)
    client.session = session

    async def prepare_side_effect(**kwargs: object) -> PreparedRequest:
        ctx = kwargs.get("ctx")
        assert isinstance(ctx, SessionContext)
        return PreparedRequest(
            url="https://example.test/rpc",
            headers={},
            body="[]",
            model="models/gemini-3.8-flash",
            ctx=ctx,
        )

    client.prepare_request = AsyncMock(side_effect=prepare_side_effect)
    monkeypatch.setattr(gemini.runtime_state, "account_service", service)
    monkeypatch.setattr(gemini.runtime_state, "rotator", rotator)
    monkeypatch.setattr(gemini.runtime_state, "client", client)
    monkeypatch.setattr(gemini.runtime_state, "record", MagicMock())
    monkeypatch.setattr(account_orchestrator, "_last_switch_time", 0.0)
    return service, session, rotator, client, accounts


def _gemini_req() -> GeminiGenerateContentRequest:
    return GeminiGenerateContentRequest.model_validate(
        {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
    )


async def _read_stream_errors(response: StreamingResponse) -> list[dict[str, Any]]:
    chunks = [
        chunk if isinstance(chunk, str) else bytes(chunk).decode("utf-8")
        async for chunk in response.body_iterator
    ]
    text = "".join(chunks)
    return [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_single_account_503_caps_at_two_retries_with_exponential_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    _service, session, _rotator, client, _accounts = await _setup_accounts_runtime(
        tmp_path, monkeypatch, tiers=["Pro"], subdir="single_503_cap"
    )
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr(gemini.asyncio, "sleep", fake_sleep)

    if stream:

        async def failing_stream(**_kwargs: object):
            raise RequestError(503, "Service temporarily overloaded")
            yield  # pragma: no cover

        client.stream_generate_content = MagicMock(side_effect=failing_stream)
    else:
        client.generate_content = AsyncMock(
            side_effect=RequestError(503, "Service temporarily overloaded")
        )

    if stream:
        resp = await gemini.handle_gemini_generate_content(
            "gemini-3.8-flash", _gemini_req(), client, stream=True
        )
        assert isinstance(resp, StreamingResponse)
        payloads = await _read_stream_errors(resp)
        assert payloads[-1]["error"]["code"] == 503
        assert client.stream_generate_content.call_count == 3
    else:
        with pytest.raises(HTTPException) as exc_info:
            await gemini.handle_gemini_generate_content(
                "gemini-3.8-flash", _gemini_req(), client, stream=False
            )
        assert exc_info.value.status_code == 503
        assert client.generate_content.await_count == 3

    assert len(sleep_delays) == 2
    assert 2.0 <= sleep_delays[0] <= 3.0
    assert 4.0 <= sleep_delays[1] <= 5.0
    assert session.is_ready is True


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_single_account_503_recovers_within_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    _service, _session, rotator, client, _accounts = await _setup_accounts_runtime(
        tmp_path, monkeypatch, tiers=["Pro"], subdir="single_503_recover"
    )
    monkeypatch.setattr(rotator, "_schedule_debounced_save", lambda *_a, **_kw: None)
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr(gemini.asyncio, "sleep", fake_sleep)

    calls = 0
    if stream:

        async def recovering_stream(**_kwargs: object):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise RequestError(503, "Service temporarily overloaded")
            yield "body", "recovered_single"
            yield "finish_reason", 1

        client.stream_generate_content = MagicMock(side_effect=recovering_stream)
        resp = await gemini.handle_gemini_generate_content(
            "gemini-3.8-flash", _gemini_req(), client, stream=True
        )
        assert isinstance(resp, StreamingResponse)
        payloads = await _read_stream_errors(resp)
        assert any("recovered_single" in json.dumps(p) for p in payloads)
        assert client.stream_generate_content.call_count == 3
    else:
        client.generate_content = AsyncMock(
            side_effect=[
                RequestError(503, "Service temporarily overloaded"),
                RequestError(503, "Service temporarily overloaded"),
                ModelOutput(
                    candidates=[Candidate(text="recovered_single", finish_reason=1)]
                ),
            ]
        )
        res = await gemini.handle_gemini_generate_content(
            "gemini-3.8-flash", _gemini_req(), client, stream=False
        )
        assert isinstance(res, GeminiGenerateContentResponse)
        assert res.candidates[0].content.parts[0].text == "recovered_single"
        assert client.generate_content.await_count == 3

    assert len(sleep_delays) == 2
    assert 2.0 <= sleep_delays[0] <= 3.0
    assert 4.0 <= sleep_delays[1] <= 5.0


@pytest.mark.asyncio
async def test_single_account_5xx_env_overrides_and_16s_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _service, _session, _rotator, client, _accounts = await _setup_accounts_runtime(
        tmp_path, monkeypatch, tiers=["Pro"], subdir="single_503_env"
    )
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr(gemini.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(gemini.random, "uniform", lambda _a, _b: 0.5)
    monkeypatch.setenv("AISTUDIO_SAME_ACCOUNT_5XX_MAX_RETRIES", "5")
    monkeypatch.setenv("AISTUDIO_SAME_ACCOUNT_5XX_BACKOFF_BASE_SECONDS", "4.0")

    client.generate_content = AsyncMock(
        side_effect=RequestError(503, "Service temporarily overloaded")
    )
    with pytest.raises(HTTPException) as exc_info:
        await gemini.handle_gemini_generate_content(
            "gemini-3.8-flash", _gemini_req(), client, stream=False
        )
    assert exc_info.value.status_code == 503
    assert client.generate_content.await_count == 5
    # base=4.0, attempt 0..3: 4, 8, 16, 16 (capped at 16.0) + 0.5 jitter
    assert sleep_delays == [4.5, 8.5, 16.5, 16.5]

    # Zero cap disables same-account retries completely
    sleep_delays.clear()
    client.generate_content.reset_mock()
    monkeypatch.setenv("AISTUDIO_SAME_ACCOUNT_5XX_MAX_RETRIES", "0")
    with pytest.raises(HTTPException) as exc_info:
        await gemini.handle_gemini_generate_content(
            "gemini-3.8-flash", _gemini_req(), client, stream=False
        )
    assert exc_info.value.status_code == 503
    assert client.generate_content.await_count == 1
    assert sleep_delays == []

    # Zero backoff allows retries without sleeping
    sleep_delays.clear()
    client.generate_content.reset_mock()
    monkeypatch.setenv("AISTUDIO_SAME_ACCOUNT_5XX_MAX_RETRIES", "2")
    monkeypatch.setenv("AISTUDIO_SAME_ACCOUNT_5XX_BACKOFF_BASE_SECONDS", "0")
    with pytest.raises(HTTPException) as exc_info:
        await gemini.handle_gemini_generate_content(
            "gemini-3.8-flash", _gemini_req(), client, stream=False
        )
    assert exc_info.value.status_code == 503
    assert client.generate_content.await_count == 3
    assert sleep_delays == []


@pytest.mark.asyncio
async def test_try_switch_account_disallow_same_account_reset_preserves_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, session, _rotator, _client, accounts = await _setup_accounts_runtime(
        tmp_path, monkeypatch, tiers=["Pro"], subdir="disallow_reset"
    )
    activation = AsyncMock(wraps=service.activate_account)
    monkeypatch.setattr(service, "activate_account", activation)
    original_ctx = session.active_context

    switched = await try_switch_account(
        model="gemini-3.8-flash",
        failed_account_id=accounts[0].id,
        allow_same_account_reset=False,
    )
    assert switched is False
    activation.assert_not_awaited()
    assert session.is_ready is True
    assert session.active_context is original_ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_multi_account_503_switches_immediately_with_zero_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    _service, _session, _rotator, client, accounts = await _setup_accounts_runtime(
        tmp_path, monkeypatch, tiers=["Pro", "Pro"], subdir="multi_503"
    )
    sleep_mock = AsyncMock()
    monkeypatch.setattr(gemini.asyncio, "sleep", sleep_mock)

    used_accounts: list[str] = []

    def record_ctx(kwargs: dict[str, object]) -> None:
        prepared = kwargs.get("prepared")
        assert isinstance(prepared, PreparedRequest)
        assert prepared.ctx is not None and prepared.ctx.auth_file
        used_accounts.append(Path(prepared.ctx.auth_file).parent.name)

    if stream:

        async def failing_stream(**kwargs: object):
            record_ctx(kwargs)
            raise RequestError(503, "Model overloaded")
            yield  # pragma: no cover

        client.stream_generate_content = MagicMock(side_effect=failing_stream)
        resp = await gemini.handle_gemini_generate_content(
            "gemini-3.8-flash", _gemini_req(), client, stream=True
        )
        assert isinstance(resp, StreamingResponse)
        payloads = await _read_stream_errors(resp)
        assert payloads[-1]["error"]["code"] == 503
        assert client.stream_generate_content.call_count == gemini.MAX_RETRIES
    else:

        async def failing_generate(**kwargs: object):
            record_ctx(kwargs)
            raise RequestError(503, "Model overloaded")

        client.generate_content = AsyncMock(side_effect=failing_generate)
        with pytest.raises(HTTPException) as exc_info:
            await gemini.handle_gemini_generate_content(
                "gemini-3.8-flash", _gemini_req(), client, stream=False
            )
        assert exc_info.value.status_code == 503
        assert client.generate_content.await_count == gemini.MAX_RETRIES

    sleep_mock.assert_not_awaited()
    assert set(used_accounts) == {accounts[0].id, accounts[1].id}


def test_parse_retry_after_seconds() -> None:
    assert gemini.parse_retry_after_seconds(
        "Quota exceeded. Please retry in 29.870716987s."
    ) == pytest.approx(31.370716987)
    assert gemini.parse_retry_after_seconds(
        "Please retry in 16.233565021s."
    ) == pytest.approx(17.733565021)
    assert gemini.parse_retry_after_seconds("please RETRY in  10 s") == pytest.approx(
        11.5
    )
    assert gemini.parse_retry_after_seconds("Please retry in 0.2s") == pytest.approx(
        1.7
    )
    assert gemini.parse_retry_after_seconds("") is None
    assert gemini.parse_retry_after_seconds("Resource exhausted") is None
    assert gemini.parse_retry_after_seconds("Please retry in 0s") is None
    assert gemini.parse_retry_after_seconds("Please retry in -5s") is None
    assert gemini.parse_retry_after_seconds("Please retry in abcs") is None


def test_rotator_record_rate_limited_honors_retry_after_and_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        rotator_module, "get_seconds_until_pacific_midnight", lambda: 43200.0
    )
    cooldowns = get_configured_rotator_settings()["cooldowns"]
    assert isinstance(cooldowns, dict)
    cd_short = float(str(cooldowns["rate_limited_short"]))
    cd_drip = float(str(cooldowns["rate_limited_drip"]))
    cd_drip_ext = float(str(cooldowns["rate_limited_drip_extended"]))

    store = AccountStore(accounts_dir=tmp_path / "rotator_retry_after")
    acc = store.save_account(
        name="Acc",
        email="acc@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "sid"}]},
    )
    rotator = AccountRotator(store)

    # 1. Non-daily, non-drip, limit_count=1 uses retry_after_seconds instead of cd_short
    rotator.record_rate_limited(
        acc.id, model="gemini-3.8-flash", retry_after_seconds=18.0
    )
    stats = rotator.get_account_stats(acc.id)
    assert stats is not None
    rem1 = stats.get_cooldown_remaining("gemini-3.8-flash")
    assert 15.0 < rem1 <= 18.0

    # 2. limit_count=2 with huge retry_after_seconds is clamped by cd_drip
    rotator.record_rate_limited(
        acc.id, model="gemini-3.8-flash", retry_after_seconds=9999.0
    )
    rem2 = stats.get_cooldown_remaining("gemini-3.8-flash")
    assert cd_short < rem2 <= cd_drip

    # 3. limit_count=3 escalates to drip_mode and ignores retry_after_seconds
    rotator.record_rate_limited(
        acc.id, model="gemini-3.8-flash", retry_after_seconds=18.0
    )
    m_stats = stats.get_model_daily("gemini-3.8-flash")
    assert m_stats.drip_mode is True
    rem3 = stats.get_cooldown_remaining("gemini-3.8-flash")
    assert 18.0 < rem3 <= cd_drip

    # 4. limit_count=5 escalates to cd_drip_ext
    rotator.record_rate_limited(
        acc.id, model="gemini-3.8-flash", retry_after_seconds=18.0
    )
    rotator.record_rate_limited(
        acc.id, model="gemini-3.8-flash", retry_after_seconds=18.0
    )
    rem5 = stats.get_cooldown_remaining("gemini-3.8-flash")
    assert cd_drip < rem5 <= cd_drip_ext

    # 5. retry_after_seconds=None falls back to cd_short
    rotator.record_rate_limited(acc.id, model="gemini-2.5-flash")
    rem_short = stats.get_cooldown_remaining("gemini-2.5-flash")
    assert (cd_short - 3.0) <= rem_short <= cd_short

    # 6. daily=True ignores retry_after_seconds and locks until Pacific midnight
    rotator.record_rate_limited(
        acc.id, model="gemini-2.5-pro", daily=True, retry_after_seconds=18.0
    )
    rem_daily = stats.get_cooldown_remaining("gemini-2.5-pro")
    assert rem_daily > cd_drip_ext


@pytest.mark.asyncio
async def test_handle_attempt_exception_429_applies_parsed_retry_after_to_rotator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _service, session, rotator, _client, accounts = await _setup_accounts_runtime(
        tmp_path, monkeypatch, tiers=["Pro"], subdir="exc_429_retry_after"
    )
    monkeypatch.setattr(
        rotator_module, "get_seconds_until_pacific_midnight", lambda: 43200.0
    )
    with pytest.raises(HTTPException) as exc_info:
        await gemini.handle_attempt_exception(
            UsageLimitExceeded(
                "HTTP 429: You exceeded your current quota. Please retry in 16.233565021s."
            ),
            attempt=0,
            model_path="gemini-3.8-flash",
            normalized_model="models/gemini-3.8-flash",
            request_ctx=session.active_context,
        )
    assert exc_info.value.status_code == 429
    assert exc_info.value.headers is not None
    assert 15 <= int(exc_info.value.headers["Retry-After"]) <= 18
    stats = rotator.get_account_stats(accounts[0].id)
    assert stats is not None
    rem = stats.get_cooldown_remaining("models/gemini-3.8-flash")
    assert 15.0 < rem <= 18.0


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gemini-3.8-flash", "gemini-4-argon[防截断]"])
async def test_openai_stream_preflight_returns_real_http_429_when_all_cooling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    await get_reply_cache().configure(2)
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret"}))
    _service, _session, rotator, client, accounts = await _setup_accounts_runtime(
        tmp_path, monkeypatch, tiers=["Pro"], subdir="openai_preflight_429"
    )
    base = model.removesuffix("[防截断]")
    rotator.record_rate_limited(accounts[0].id, model=base, retry_after_seconds=25.0)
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
                    "stream": True,
                },
            )
    finally:
        app.dependency_overrides.pop(get_client, None)

    assert resp.status_code == 429
    assert "Retry-After" in resp.headers
    assert 1 <= int(resp.headers["Retry-After"]) <= 25
    assert "text/event-stream" not in resp.headers.get("content-type", "")
    client.prepare_request.assert_not_called()


@pytest.mark.asyncio
async def test_openai_stream_reply_cache_replay_succeeds_while_cooling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = get_reply_cache()
    await cache.configure(2)
    owner = "preflight-replay-owner"
    await cache.save(
        owner,
        {
            "id": "chatcmpl-cached",
            "object": "chat.completion",
            "created": 1,
            "model": "gemini-3.8-flash",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "cached ok"},
                    "finish_reason": "stop",
                }
            ],
        },
    )
    entry_id = (await cache.status())["entries"][0]["id"]
    await cache.arm(entry_id)

    monkeypatch.setattr(settings, "api_keys", frozenset({"secret"}))
    from aistudio_api.api.routes_openai import _reply_cache_owner

    _service, _session, rotator, client, accounts = await _setup_accounts_runtime(
        tmp_path, monkeypatch, tiers=["Pro"], subdir="openai_cache_cooling"
    )
    rotator.record_rate_limited(
        accounts[0].id, model="gemini-3.8-flash", retry_after_seconds=25.0
    )
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: client)
    monkeypatch.setitem(app.dependency_overrides, _reply_cache_owner, lambda: owner)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http_client:
            resp = await http_client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer secret"},
                json={
                    "model": "gemini-3.8-flash",
                    "messages": [{"role": "user", "content": "hello"}],
                    "stream": True,
                },
            )
    finally:
        app.dependency_overrides.pop(get_client, None)
        app.dependency_overrides.pop(_reply_cache_owner, None)

    assert resp.status_code == 200
    assert resp.headers["X-Aistudio-Reply-Cache"] == "replay"
    assert "cached ok" in resp.text


@pytest.mark.asyncio
async def test_gemini_stream_preflight_returns_real_http_429_when_all_cooling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret"}))
    _service, _session, rotator, client, accounts = await _setup_accounts_runtime(
        tmp_path, monkeypatch, tiers=["Pro"], subdir="gemini_preflight_429"
    )
    rotator.record_rate_limited(
        accounts[0].id, model="gemini-3.8-flash", retry_after_seconds=22.0
    )

    with pytest.raises(HTTPException) as exc_info:
        await gemini.handle_gemini_generate_content(
            "gemini-3.8-flash", _gemini_req(), client, stream=True
        )
    assert exc_info.value.status_code == 429
    assert exc_info.value.headers is not None
    assert 1 <= int(exc_info.value.headers["Retry-After"]) <= 22

    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: client)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http_client:
            resp = await http_client.post(
                "/v1beta/models/gemini-3.8-flash:streamGenerateContent",
                headers={"x-goog-api-key": "secret"},
                json={"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
            )
    finally:
        app.dependency_overrides.pop(get_client, None)

    assert resp.status_code == 429
    assert "Retry-After" in resp.headers
    assert 1 <= int(resp.headers["Retry-After"]) <= 22
    assert "text/event-stream" not in resp.headers.get("content-type", "")
    assert resp.json()["error"]["code"] == 429
    client.prepare_request.assert_not_called()


@pytest.mark.asyncio
async def test_preflight_respects_tier_constraints_and_403_missing_paid_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _session, rotator, _client, accounts = await _setup_accounts_runtime(
        tmp_path, monkeypatch, tiers=["Free", "Pro"], subdir="preflight_tiers"
    )
    # Free is healthy, Pro is cooling down -> Pro model preflight returns 429, Free model passes
    rotator.record_rate_limited(
        accounts[1].id, model="gemini-4-argon", retry_after_seconds=19.0
    )
    with pytest.raises(HTTPException) as exc_429:
        preflight_check_account_availability("gemini-4-argon")
    assert exc_429.value.status_code == 429
    assert exc_429.value.headers is not None
    assert 1 <= int(exc_429.value.headers["Retry-After"]) <= 19

    preflight_check_account_availability("gemini-3.8-flash")

    # Disable Pro account -> Pro model preflight returns 403
    service.toggle_account_enabled(accounts[1].id, False)
    with pytest.raises(HTTPException) as exc_403:
        preflight_check_account_availability("gemini-4-argon")
    assert exc_403.value.status_code == 403
