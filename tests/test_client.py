"""Tests for DeepSeekClient using respx to mock the deepseek.fr HTTP calls."""

import httpx
import pytest
import respx
from fastapi import HTTPException

import main
from main import AJAX_URL, BASE_URL, DeepSeekClient


def _sse(*deltas, done=True):
    """Build a Server-Sent-Events body with one JSON `delta` per event."""
    events = []
    for d in deltas:
        events.append(f'data: {{"delta": "{d}"}}')
    body = "\n\n".join(events)
    if body:
        body += "\n\n"
    if done:
        body += "data: [DONE]\n\n"
    return body


@pytest.mark.asyncio
async def test_get_client_reused_without_proxy():
    client = DeepSeekClient()
    c1 = await client._get_client()
    c2 = await client._get_client()
    assert c1 is c2
    assert not c1.is_closed
    await client.close()
    assert c1.is_closed


@pytest.mark.asyncio
async def test_get_client_recreated_after_close():
    client = DeepSeekClient()
    c1 = await client._get_client()
    await client.close()
    c2 = await client._get_client()
    assert c2 is not c1
    assert not c2.is_closed
    await client.close()


@pytest.mark.asyncio
async def test_get_client_with_proxy_builds_transport():
    client = DeepSeekClient(proxy="http://127.0.0.1:7890")
    c = await client._get_client()
    assert c is not None
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_ensure_cookie_success():
    respx.get(BASE_URL).mock(return_value=httpx.Response(200, text="<html></html>"))
    client = DeepSeekClient()
    await client._ensure_cookie()  # should not raise
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_ensure_cookie_raises_on_error_status():
    respx.get(BASE_URL).mock(return_value=httpx.Response(500))
    client = DeepSeekClient()
    with pytest.raises(httpx.HTTPStatusError):
        await client._ensure_cookie()
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_refresh_nonce_success():
    respx.post(AJAX_URL).mock(return_value=httpx.Response(
        200, json={"success": True, "data": {"nonce": "abc123"}}))
    client = DeepSeekClient()
    nonce = await client._refresh_nonce("27645")
    assert nonce == "abc123"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_refresh_nonce_failure_raises():
    respx.post(AJAX_URL).mock(return_value=httpx.Response(
        200, json={"success": False, "data": {}}))
    client = DeepSeekClient()
    with pytest.raises(RuntimeError, match="Nonce refresh failed"):
        await client._refresh_nonce("27645")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_cache_message_success():
    respx.post(AJAX_URL).mock(return_value=httpx.Response(
        200, json={"success": True, "data": {"cache_key": "key-1"}}))
    client = DeepSeekClient()
    key = await client._cache_message("hello", "nonce", "27645", "sid", "cid")
    assert key == "key-1"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_cache_message_retries_on_nonce_failure():
    route = respx.post(AJAX_URL)
    route.side_effect = [
        httpx.Response(200, json={"success": False,
                                  "data": {"code": "nonce_failure_cache_sse"}}),
        httpx.Response(200, json={"success": True, "data": {"nonce": "fresh"}}),
        httpx.Response(200, json={"success": True, "data": {"cache_key": "key-2"}}),
    ]
    client = DeepSeekClient()
    key = await client._cache_message("hello", "old-nonce", "27645", "sid", "cid")
    assert key == "key-2"
    assert route.call_count == 3
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_cache_message_other_failure_raises():
    respx.post(AJAX_URL).mock(return_value=httpx.Response(
        200, json={"success": False, "data": {"code": "some_other_error"}}))
    client = DeepSeekClient()
    with pytest.raises(RuntimeError, match="Cache message failed"):
        await client._cache_message("hello", "nonce", "27645", "sid", "cid")
    await client.close()


@pytest.mark.asyncio
async def test_chat_stream_unknown_model_raises():
    client = DeepSeekClient()
    with pytest.raises(HTTPException) as exc:
        async for _ in client.chat_stream("hi", "not-a-model"):
            pass
    assert exc.value.status_code == 400
    await client.close()


@pytest.mark.asyncio
async def test_chat_non_stream_unknown_model_raises():
    client = DeepSeekClient()
    with pytest.raises(HTTPException) as exc:
        await client.chat_non_stream("hi", "not-a-model")
    assert exc.value.status_code == 400
    await client.close()


def _mock_full_flow(sse_body):
    """Register the cookie/nonce/cache/stream routes for a full chat call."""
    # The SSE stream is a GET with query params on AJAX_URL. Register it before
    # the broad cookie route so respx matches it first (first match wins).
    respx.get(url__startswith=f"{AJAX_URL}?action=aipkit_frontend_chat_stream").mock(
        return_value=httpx.Response(200, text=sse_body,
                                    headers={"content-type": "text/event-stream"}))

    def ajax_side_effect(request):
        content = request.content.decode()
        if "aipkit_get_frontend_chat_nonce" in content:
            return httpx.Response(200, json={"success": True, "data": {"nonce": "n1"}})
        if "aipkit_cache_sse_message" in content:
            return httpx.Response(200, json={"success": True, "data": {"cache_key": "ck1"}})
        return httpx.Response(400)

    respx.post(AJAX_URL).mock(side_effect=ajax_side_effect)
    respx.get(BASE_URL).mock(return_value=httpx.Response(200, text="<html></html>"))


@pytest.mark.asyncio
@respx.mock
async def test_chat_stream_full_flow_yields_deltas_and_stop():
    _mock_full_flow(_sse("Hello", " world"))
    client = DeepSeekClient()
    chunks = [c async for c in client.chat_stream("hi", "deepseek-v4-flash")]
    contents = [c["choices"][0]["delta"].get("content")
                for c in chunks if c["choices"][0]["delta"].get("content")]
    assert "".join(contents) == "Hello world"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_chat_non_stream_full_flow_returns_completion():
    _mock_full_flow(_sse("Hello", " world"))
    client = DeepSeekClient()
    result = await client.chat_non_stream("hi", "deepseek-v4-flash")
    assert result["object"] == "chat.completion"
    assert result["choices"][0]["message"]["content"] == "Hello world"
    usage = result["usage"]
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_chat_stream_skips_malformed_and_non_data_events():
    # An event with no `data:` line, an unparseable data line, then a good one.
    body = (
        ": comment only\n\n"
        "data: not-json\n\n"
        'data: {"delta": "ok"}\n\n'
        "data: [DONE]\n\n"
    )
    _mock_full_flow(body)
    client = DeepSeekClient()
    chunks = [c async for c in client.chat_stream("hi", "deepseek-v4-flash")]
    contents = [c["choices"][0]["delta"].get("content")
                for c in chunks if c["choices"][0]["delta"].get("content")]
    assert "".join(contents) == "ok"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_chat_non_stream_skips_malformed_and_non_data_events():
    body = (
        ": comment only\n\n"
        "data: not-json\n\n"
        'data: {"delta": "ok"}\n\n'
        "data: [DONE]\n\n"
    )
    _mock_full_flow(body)
    client = DeepSeekClient()
    result = await client.chat_non_stream("hi", "deepseek-v4-flash")
    assert result["choices"][0]["message"]["content"] == "ok"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_chat_non_stream_empty_response_raises():
    _mock_full_flow(_sse())  # only [DONE], no deltas
    client = DeepSeekClient()
    with pytest.raises(RuntimeError, match="empty response"):
        await client.chat_non_stream("hi", "deepseek-v4-flash")
    await client.close()


@pytest.mark.asyncio
async def test_close_is_idempotent():
    client = DeepSeekClient()
    await client._get_client()
    await client.close()
    await client.close()  # should not raise
