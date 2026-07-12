"""Endpoint tests using FastAPI's TestClient with the upstream client mocked."""

import json

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture
def client():
    with TestClient(main.app) as c:
        yield c


def test_list_models(client):
    resp = client.get("/v1/models")
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "list"
    ids = {m["id"] for m in body["data"]}
    assert ids == {"deepseek-v4-flash", "deepseek-chat", "deepseek-v4-pro", "deepseek-reasoner"}
    for m in body["data"]:
        assert m["object"] == "model"
        assert m["owned_by"] == "deepseek"


def test_health_reports_proxy(client, monkeypatch):
    monkeypatch.setattr(main, "PROXY_URL", "http://proxy:7890")
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "proxy": "http://proxy:7890"}


def test_chat_completions_requires_messages(client):
    resp = client.post("/v1/chat/completions", json={"model": "deepseek-v4-flash", "messages": []})
    assert resp.status_code == 400
    assert resp.json()["detail"] == "messages is required"


def test_chat_completions_requires_user_message(client):
    resp = client.post("/v1/chat/completions", json={
        "model": "deepseek-v4-flash",
        "messages": [{"role": "system", "content": "hi"}],
    })
    assert resp.status_code == 400
    assert resp.json()["detail"] == "At least one user message is required"


def test_chat_completions_non_stream_success(client, monkeypatch):
    captured = {}

    async def fake_non_stream(message, model):
        captured["message"] = message
        captured["model"] = model
        return {
            "id": "chatcmpl-x",
            "object": "chat.completion",
            "created": 1700000000,
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "Hello there"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        }

    monkeypatch.setattr(main.ds_client, "chat_non_stream", fake_non_stream)
    resp = client.post("/v1/chat/completions", json={
        "model": "deepseek-v4-flash",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["choices"][0]["message"]["content"] == "Hello there"
    # the prompt handed to the client contains the user content
    assert "hi" in captured["message"]
    assert captured["model"] == "deepseek-v4-flash"


def test_chat_completions_non_stream_parses_tool_calls(client, monkeypatch):
    tool_json = json.dumps({
        "tool_calls": [
            {"function": {"name": "get_weather", "arguments": '{"city": "Paris"}'}}
        ]
    })

    async def fake_non_stream(message, model):
        return {
            "id": "chatcmpl-x",
            "object": "chat.completion",
            "created": 1700000000,
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": tool_json},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        }

    monkeypatch.setattr(main.ds_client, "chat_non_stream", fake_non_stream)
    resp = client.post("/v1/chat/completions", json={
        "model": "deepseek-v4-flash",
        "messages": [{"role": "user", "content": "weather?"}],
    })
    assert resp.status_code == 200
    msg = resp.json()["choices"][0]["message"]
    assert msg["content"] == ""
    assert msg["tool_calls"][0]["function"]["name"] == "get_weather"


def test_chat_completions_injects_tools_prompt(client, monkeypatch):
    captured = {}

    async def fake_non_stream(message, model):
        captured["message"] = message
        return {
            "id": "chatcmpl-x", "object": "chat.completion", "created": 1,
            "model": model,
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    monkeypatch.setattr(main.ds_client, "chat_non_stream", fake_non_stream)
    resp = client.post("/v1/chat/completions", json={
        "model": "deepseek-v4-flash",
        "messages": [{"role": "user", "content": "weather?"}],
        "tools": [{
            "type": "function",
            "function": {"name": "get_weather", "description": "w",
                         "parameters": {"type": "object",
                                        "properties": {"city": {"type": "string"}},
                                        "required": ["city"]}},
        }],
    })
    assert resp.status_code == 200
    assert "=== TOOL INSTRUCTIONS ===" in captured["message"]
    assert "get_weather" in captured["message"]


def test_chat_completions_stream_yields_sse(client, monkeypatch):
    async def fake_stream(message, model):
        for delta in ["Hello", " world"]:
            yield {
                "id": "chatcmpl-x", "object": "chat.completion.chunk",
                "created": 1, "model": model,
                "choices": [{"index": 0, "delta": {"content": delta},
                             "finish_reason": None}],
            }
        yield {
            "id": "chatcmpl-x", "object": "chat.completion.chunk",
            "created": 1, "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }

    monkeypatch.setattr(main.ds_client, "chat_stream", fake_stream)
    resp = client.post("/v1/chat/completions", json={
        "model": "deepseek-v4-flash",
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert resp.status_code == 200
    text = resp.text
    assert "Hello" in text
    assert "world" in text
    assert text.strip().endswith("data: [DONE]")


def test_chat_completions_stream_empty_response_reports_error(client, monkeypatch):
    async def fake_stream(message, model):
        # emit only a finish chunk with no content
        yield {
            "id": "chatcmpl-x", "object": "chat.completion.chunk",
            "created": 1, "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }

    monkeypatch.setattr(main.ds_client, "chat_stream", fake_stream)
    resp = client.post("/v1/chat/completions", json={
        "model": "deepseek-v4-flash",
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert resp.status_code == 200
    assert "upstream_empty_response" in resp.text
    assert resp.text.strip().endswith("data: [DONE]")


def test_chat_completions_stream_appends_tool_calls(client, monkeypatch):
    tool_json = json.dumps({
        "tool_calls": [{"function": {"name": "f", "arguments": "{}"}}]
    })

    async def fake_stream(message, model):
        yield {
            "id": "chatcmpl-x", "object": "chat.completion.chunk",
            "created": 1, "model": model,
            "choices": [{"index": 0, "delta": {"content": tool_json},
                         "finish_reason": None}],
        }
        yield {
            "id": "chatcmpl-x", "object": "chat.completion.chunk",
            "created": 1, "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }

    monkeypatch.setattr(main.ds_client, "chat_stream", fake_stream)
    resp = client.post("/v1/chat/completions", json={
        "model": "deepseek-v4-flash",
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert resp.status_code == 200
    assert '"tool_calls"' in resp.text
    assert '"name": "f"' in resp.text


def test_chat_completions_stream_reports_internal_error(client, monkeypatch):
    async def fake_stream(message, model):
        raise RuntimeError("boom")
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(main.ds_client, "chat_stream", fake_stream)
    resp = client.post("/v1/chat/completions", json={
        "model": "deepseek-v4-flash",
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert resp.status_code == 200
    assert "internal_error" in resp.text
    assert "boom" in resp.text
