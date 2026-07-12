"""
DeepSeek.fr OpenAI-Compatible API Proxy
========================================
逆向 deepseek.fr 的两个模型 (V4-Flash / V4-Pro) 并提供 OpenAI 格式兼容的中转服务。

模型映射:
- deepseek-v4-flash (alias: deepseek-chat) -> bot_id=27645, post_id=27569
- deepseek-v4-pro   (alias: deepseek-reasoner) -> bot_id=27647, post_id=27616

使用方式:
    uv run python main.py
    # 或带代理
    PROXY_URL=http://127.0.0.1:7890 uv run python main.py
"""

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

# =============================================================================
# 配置
# =============================================================================

BASE_URL = "https://deepseek.fr"
AJAX_URL = f"{BASE_URL}/wp-admin/admin-ajax.php"

MODEL_MAP = {
    "deepseek-v4-flash": {"bot_id": "27645", "post_id": "27569"},
    "deepseek-chat":     {"bot_id": "27645", "post_id": "27569"},
    "deepseek-v4-pro":   {"bot_id": "27647", "post_id": "27616"},
    "deepseek-reasoner": {"bot_id": "27647", "post_id": "27616"},
}

PROXY_URL: Optional[str] = os.environ.get("PROXY_URL") or os.environ.get("HTTP_PROXY") or None
logger = logging.getLogger(__name__)


class UpstreamError(RuntimeError):
    def __init__(self, message: str, error_type: str = "upstream_error"):
        super().__init__(message)
        self.error_type = error_type


def error_details(exc: Exception) -> tuple[int, dict]:
    if isinstance(exc, UpstreamError):
        return 502, {"error": {"message": str(exc), "type": exc.error_type}}
    if isinstance(exc, httpx.TimeoutException):
        return 504, {
            "error": {
                "message": "deepseek.fr timed out while processing the request",
                "type": "upstream_timeout",
            }
        }
    if isinstance(exc, httpx.RequestError):
        return 502, {
            "error": {
                "message": "Unable to connect to deepseek.fr",
                "type": "upstream_connection_error",
            }
        }

    logger.exception("Unexpected chat completion error", exc_info=exc)
    return 500, {
        "error": {
            "message": "Internal server error",
            "type": "internal_error",
        }
    }

# =============================================================================
# HTTP 客户端
# =============================================================================

class DeepSeekClient:
    """管理 deepseek.fr 的会话、nonce 和 API 调用。"""

    def __init__(self, proxy: Optional[str] = None):
        self.proxy = proxy
        self._client: Optional[httpx.AsyncClient] = None
        self._lock = asyncio.Lock()

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            transport = None
            if self.proxy:
                transport = httpx.AsyncHTTPTransport(proxy=self.proxy)
            self._client = httpx.AsyncClient(
                transport=transport,
                timeout=httpx.Timeout(30.0, connect=10.0),
                follow_redirects=True,
            )
        return self._client

    @staticmethod
    def _check_response(response: httpx.Response, operation: str) -> None:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise UpstreamError(
                f"deepseek.fr {operation} returned HTTP {response.status_code}",
                "upstream_http_error",
            ) from exc

    @staticmethod
    def _parse_json_response(response: httpx.Response, operation: str) -> dict:
        try:
            data = response.json()
        except json.JSONDecodeError as exc:
            raise UpstreamError(
                f"deepseek.fr {operation} returned invalid JSON",
                "upstream_invalid_response",
            ) from exc
        if not isinstance(data, dict):
            raise UpstreamError(
                f"deepseek.fr {operation} returned an unexpected response",
                "upstream_invalid_response",
            )
        return data

    @staticmethod
    def _parse_sse_payload(data: str) -> str:
        try:
            parsed = json.loads(data)
        except json.JSONDecodeError as exc:
            raise UpstreamError(
                "deepseek.fr stream returned invalid JSON",
                "upstream_invalid_response",
            ) from exc

        if not isinstance(parsed, dict):
            raise UpstreamError(
                "deepseek.fr stream returned an unexpected payload",
                "upstream_invalid_response",
            )

        if parsed.get("error") or parsed.get("success") is False:
            error = parsed.get("error") or parsed.get("data")
            if isinstance(error, dict):
                message = error.get("message") or error.get("code")
            else:
                message = error
            suffix = f": {message}" if message else ""
            raise UpstreamError(
                f"deepseek.fr stream reported an error{suffix}",
                "upstream_stream_error",
            )

        delta = parsed.get("delta", "")
        if not isinstance(delta, str):
            raise UpstreamError(
                "deepseek.fr stream returned a non-text delta",
                "upstream_invalid_response",
            )
        return delta

    @staticmethod
    async def _iter_sse_data(
        response: httpx.Response,
    ) -> AsyncGenerator[str, None]:
        data_lines: list[str] = []
        async for line in response.aiter_lines():
            if line:
                if line.startswith("data:"):
                    value = line[5:]
                    data_lines.append(value[1:] if value.startswith(" ") else value)
                continue
            if data_lines:
                yield "\n".join(data_lines)
                data_lines = []
        if data_lines:
            yield "\n".join(data_lines)

    async def _ensure_cookie(self) -> None:
        client = await self._get_client()
        resp = await client.get(
            BASE_URL,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        self._check_response(resp, "session request")

    async def _refresh_nonce(self, bot_id: str) -> str:
        client = await self._get_client()
        resp = await client.post(
            AJAX_URL,
            data={"action": "aipkit_get_frontend_chat_nonce", "bot_id": bot_id},
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": BASE_URL + "/",
            },
        )
        self._check_response(resp, "nonce request")
        data = self._parse_json_response(resp, "nonce request")
        if not data.get("success"):
            raise UpstreamError(
                "deepseek.fr rejected the nonce request",
                "upstream_auth_error",
            )
        payload = data.get("data")
        nonce = payload.get("nonce") if isinstance(payload, dict) else None
        if not isinstance(nonce, str) or not nonce:
            raise UpstreamError(
                "deepseek.fr nonce response did not include a nonce",
                "upstream_invalid_response",
            )
        return nonce

    async def _cache_message(
        self, message: str, nonce: str, bot_id: str,
        session_id: str, conversation_uuid: str,
        retry_nonce: bool = True,
    ) -> tuple[str, str]:
        client = await self._get_client()
        resp = await client.post(
            AJAX_URL,
            data={
                "action": "aipkit_cache_sse_message",
                "message": message,
                "_ajax_nonce": nonce,
                "bot_id": bot_id,
                "session_id": session_id,
                "conversation_uuid": conversation_uuid,
            },
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": BASE_URL + "/",
            },
        )
        self._check_response(resp, "message cache request")
        data = self._parse_json_response(resp, "message cache request")
        if not data.get("success"):
            payload = data.get("data")
            code = payload.get("code") if isinstance(payload, dict) else None
            if code == "nonce_failure_cache_sse" and retry_nonce:
                new_nonce = await self._refresh_nonce(bot_id)
                return await self._cache_message(
                    message,
                    new_nonce,
                    bot_id,
                    session_id,
                    conversation_uuid,
                    retry_nonce=False,
                )
            if code == "nonce_failure_cache_sse":
                raise UpstreamError(
                    "deepseek.fr rejected the refreshed nonce",
                    "upstream_auth_error",
                )
            raise UpstreamError(
                "deepseek.fr rejected the message cache request",
                "upstream_error",
            )
        payload = data.get("data")
        cache_key = payload.get("cache_key") if isinstance(payload, dict) else None
        if not isinstance(cache_key, str) or not cache_key:
            raise UpstreamError(
                "deepseek.fr cache response did not include a cache key",
                "upstream_invalid_response",
            )
        return cache_key, nonce

    async def chat_stream(
        self, message: str, model: str,
    ) -> AsyncGenerator[dict, None]:
        """流式聊天，生成 OpenAI 兼容的 chunk 字典。"""
        mapped = MODEL_MAP.get(model)
        if not mapped:
            raise HTTPException(status_code=400, detail=f"Unknown model: {model}")

        bot_id = mapped["bot_id"]
        post_id = mapped["post_id"]
        session_id = str(uuid.uuid4())
        conversation_uuid = str(uuid.uuid4())
        completion_id = f"chatcmpl-{conversation_uuid}"

        async with self._lock:
            await self._ensure_cookie()
            nonce = await self._refresh_nonce(bot_id)
            cache_key, nonce = await self._cache_message(
                message, nonce, bot_id, session_id, conversation_uuid
            )

        ts = int(time.time() * 1000)
        sse_url = (
            f"{AJAX_URL}?action=aipkit_frontend_chat_stream"
            f"&cache_key={cache_key}"
            f"&bot_id={bot_id}"
            f"&session_id={session_id}"
            f"&conversation_uuid={conversation_uuid}"
            f"&post_id={post_id}"
            f"&_ts={ts}"
            f"&_ajax_nonce={nonce}"
        )

        client = await self._get_client()
        created = int(time.time())
        full_text = ""

        async with client.stream(
            "GET", sse_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "text/event-stream",
                "Referer": BASE_URL + "/",
            },
            timeout=httpx.Timeout(60.0, connect=10.0),
        ) as response:
            self._check_response(response, "stream request")
            async for data in self._iter_sse_data(response):
                if data == "[DONE]":
                    break
                delta = self._parse_sse_payload(data)
                if delta:
                    full_text += delta
                    yield {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": delta},
                                "finish_reason": None,
                            }
                        ],
                    }

        if not full_text.strip():
            raise UpstreamError(
                "deepseek.fr returned an empty response; retry in a few seconds",
                "upstream_empty_response",
            )

        # 结束标记
        yield {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {},
                    "finish_reason": "stop",
                }
            ],
        }

    async def chat_non_stream(self, message: str, model: str) -> dict:
        """非流式聊天，返回完整的 OpenAI 兼容响应。"""
        mapped = MODEL_MAP.get(model)
        if not mapped:
            raise HTTPException(status_code=400, detail=f"Unknown model: {model}")

        bot_id = mapped["bot_id"]
        post_id = mapped["post_id"]
        session_id = str(uuid.uuid4())
        conversation_uuid = str(uuid.uuid4())
        completion_id = f"chatcmpl-{conversation_uuid}"

        async with self._lock:
            await self._ensure_cookie()
            nonce = await self._refresh_nonce(bot_id)
            cache_key, nonce = await self._cache_message(
                message, nonce, bot_id, session_id, conversation_uuid
            )

        ts = int(time.time() * 1000)
        sse_url = (
            f"{AJAX_URL}?action=aipkit_frontend_chat_stream"
            f"&cache_key={cache_key}"
            f"&bot_id={bot_id}"
            f"&session_id={session_id}"
            f"&conversation_uuid={conversation_uuid}"
            f"&post_id={post_id}"
            f"&_ts={ts}"
            f"&_ajax_nonce={nonce}"
        )

        client = await self._get_client()
        full_text = ""

        async with client.stream(
            "GET", sse_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "text/event-stream",
                "Referer": BASE_URL + "/",
            },
            timeout=httpx.Timeout(60.0, connect=10.0),
        ) as response:
            self._check_response(response, "stream request")
            async for data in self._iter_sse_data(response):
                if data == "[DONE]":
                    break
                full_text += self._parse_sse_payload(data)

        # 空响应检测：deepseek.fr 偶发限流/故障会返回空流
        if not full_text.strip():
            raise UpstreamError(
                "deepseek.fr returned an empty response; retry in a few seconds",
                "upstream_empty_response",
            )

        # 估算 token 数 (粗略: 1 token ≈ 4 字符)
        prompt_len = len(message)
        completion_len = len(full_text)
        prompt_tokens = max(1, prompt_len // 4)
        completion_tokens = max(1, completion_len // 4)

        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": full_text,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()


# 全局客户端实例
ds_client = DeepSeekClient(proxy=PROXY_URL)

# =============================================================================
# FastAPI 应用
# =============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    print(f"[DeepSeek Proxy] Starting with proxy={PROXY_URL}")
    yield
    await ds_client.close()
    print("[DeepSeek Proxy] Shut down.")

app = FastAPI(
    title="DeepSeek.fr OpenAI-Compatible Proxy",
    description="Reverse-engineered proxy for deepseek.fr V4-Flash & V4-Pro",
    version="1.1.0",
    lifespan=lifespan,
)


@app.exception_handler(UpstreamError)
async def handle_upstream_error(_request: Request, exc: UpstreamError):
    status_code, payload = error_details(exc)
    return JSONResponse(status_code=status_code, content=payload)


@app.exception_handler(httpx.TimeoutException)
async def handle_upstream_timeout(_request: Request, exc: httpx.TimeoutException):
    status_code, payload = error_details(exc)
    return JSONResponse(status_code=status_code, content=payload)


@app.exception_handler(httpx.RequestError)
async def handle_upstream_connection_error(_request: Request, exc: httpx.RequestError):
    status_code, payload = error_details(exc)
    return JSONResponse(status_code=status_code, content=payload)


# ---------------------------------------------------------------------------
# 请求/响应模型
# ---------------------------------------------------------------------------

class ChatMessage(BaseModel):
    role: str
    content: Optional[str] = None
    name: Optional[str] = None
    tool_calls: Optional[list[dict]] = None
    tool_call_id: Optional[str] = None

class ToolFunction(BaseModel):
    name: str
    description: Optional[str] = None
    parameters: Optional[dict] = None

class Tool(BaseModel):
    type: str = "function"
    function: ToolFunction

class ToolChoiceFunction(BaseModel):
    name: str

class ToolChoice(BaseModel):
    type: str = "function"
    function: ToolChoiceFunction

class ChatCompletionRequest(BaseModel):
    model: str = Field(default="deepseek-v4-flash")
    messages: list[ChatMessage]
    stream: bool = Field(default=False)
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    top_p: Optional[float] = None
    tools: Optional[list[Tool]] = None
    tool_choice: Optional[ToolChoice] = None

class ModelInfo(BaseModel):
    id: str
    object: str = "model"
    created: int = Field(default_factory=lambda: int(time.time()))
    owned_by: str = "deepseek"


# =============================================================================
# 消息构建
# =============================================================================

def build_prompt(messages: list[ChatMessage]) -> str:
    """将 messages 列表拼接为单个 prompt 字符串。"""
    parts = []
    for msg in messages:
        content = msg.content or ""
        if msg.role == "system":
            parts.append(f"[System]\n{content}")
        elif msg.role == "user":
            parts.append(f"[User]\n{content}")
        elif msg.role == "assistant":
            if msg.tool_calls:
                tc_text = json.dumps(msg.tool_calls, ensure_ascii=False)
                parts.append(f"[Assistant]\n{content}\n[Tool Calls]\n{tc_text}")
            else:
                parts.append(f"[Assistant]\n{content}")
        elif msg.role == "tool":
            parts.append(f"[Tool Result (id={msg.tool_call_id})]\n{content}")
        else:
            parts.append(f"[{msg.role}]\n{content}")
    return "\n\n".join(parts)


def build_tools_prompt(tools: list[Tool], tool_choice: Optional[ToolChoice] = None) -> str:
    """将 tools 描述转换为 prompt 文本。"""
    lines = [
        "",
        "=== TOOL INSTRUCTIONS ===",
        "You have access to the following tools. When you need to use a tool, you MUST output ONLY a single JSON object in this exact format (no markdown, no explanations, no extra text before or after the JSON):",
        "",
        '{"tool_calls": [{"id": "call_xxx", "type": "function", "function": {"name": "tool_name", "arguments": "{\\"param\\": \\"value\\"}"}}]}',
        "",
        "Available tools:",
    ]
    for idx, tool in enumerate(tools):
        func = tool.function
        params_desc = ""
        if func.parameters and func.parameters.get("properties"):
            props = func.parameters["properties"]
            required = func.parameters.get("required", [])
            param_lines = []
            for pname, pschema in props.items():
                ptype = pschema.get("type", "any")
                req_mark = " (required)" if pname in required else ""
                param_lines.append(f"    - {pname}: {ptype}{req_mark}")
            params_desc = "\n" + "\n".join(param_lines)
        lines.append(f"{idx + 1}. {func.name}: {func.description or 'No description'}{params_desc}")

    if tool_choice:
        lines.append("")
        lines.append(f"IMPORTANT: You MUST use the tool '{tool_choice.function.name}' for this request. Output ONLY the JSON object above, nothing else.")
    else:
        lines.append("")
        lines.append("If no tool is needed, reply normally. If a tool is needed, output ONLY the JSON object above.")

    lines.append("=== END TOOL INSTRUCTIONS ===")
    lines.append("")
    return "\n".join(lines)


def try_parse_tool_calls(text: str) -> tuple[str, Optional[list[dict]]]:
    """尝试从模型回复中解析 tool_calls JSON。"""
    text = text.strip()
    candidates = []
    if text.startswith("{"):
        candidates.append(text)
    if "```json" in text:
        parts = text.split("```json")
        for part in parts[1:]:
            code = part.split("```", 1)[0].strip()
            if code.startswith("{"):
                candidates.append(code)
    if "```" in text and "```json" not in text:
        parts = text.split("```")
        for part in parts[1:]:
            code = part.split("```", 1)[0].strip()
            if code.startswith("{"):
                candidates.append(code)

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if "tool_calls" in parsed and isinstance(parsed["tool_calls"], list):
                tool_calls = []
                for tc in parsed["tool_calls"]:
                    tc_id = tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"
                    tc_type = tc.get("type") or "function"
                    func = tc.get("function", {})
                    tool_calls.append({
                        "id": tc_id,
                        "type": tc_type,
                        "function": {
                            "name": func.get("name", ""),
                            "arguments": func.get("arguments", "{}") if isinstance(func.get("arguments"), str) else json.dumps(func.get("arguments", {}), ensure_ascii=False),
                        },
                    })
                remaining = text.replace(candidate, "").strip()
                remaining = remaining.replace("```json", "").replace("```", "").strip()
                return remaining, tool_calls
        except (json.JSONDecodeError, KeyError, TypeError):
            logger.debug("Ignoring malformed tool-call candidate", exc_info=True)
            continue

    return text, None


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------

@app.get("/v1/models")
async def list_models():
    """列出可用模型。"""
    models = [
        ModelInfo(id="deepseek-v4-flash"),
        ModelInfo(id="deepseek-chat"),
        ModelInfo(id="deepseek-v4-pro"),
        ModelInfo(id="deepseek-reasoner"),
    ]
    return {"object": "list", "data": models}


@app.post("/v1/chat/completions")
async def chat_completions(request: ChatCompletionRequest):
    """OpenAI 兼容的聊天补全端点。"""
    if not request.messages:
        raise HTTPException(status_code=400, detail="messages is required")

    # 检查是否有 user 消息
    has_user = any(msg.role == "user" for msg in request.messages)
    if not has_user:
        raise HTTPException(status_code=400, detail="At least one user message is required")
    if request.model not in MODEL_MAP:
        raise HTTPException(status_code=400, detail=f"Unknown model: {request.model}")

    # 构建完整 prompt（包含 system + history + user）
    prompt = build_prompt(request.messages)

    # 如果有 tools，注入到 prompt 末尾
    if request.tools:
        tools_prompt = build_tools_prompt(request.tools, request.tool_choice)
        prompt = prompt + "\n\n" + tools_prompt

    if request.stream:
        async def event_generator():
            try:
                all_chunks = []
                async for chunk in ds_client.chat_stream(prompt, request.model):
                    all_chunks.append(chunk)
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

                # 后处理：检测流式输出中是否包含 tool_calls JSON
                full_text = ""
                for ch in all_chunks:
                    delta = ch.get("choices", [{}])[0].get("delta", {})
                    text = delta.get("content", "")
                    full_text += text

                remaining, tool_calls = try_parse_tool_calls(full_text)
                if tool_calls:
                    # 替换最后一个 finish chunk，添加 tool_calls
                    # 找到最后一个 chunk（finish_reason=stop 的那个）
                    if all_chunks:
                        # 移除之前已经 yield 的最后一个 chunk，重新 yield 带 tool_calls 的版本
                        # 但 SSE 已经发送了，无法撤回。所以只能在最后追加一个修正 chunk。
                        # OpenAI 规范中，tool_calls 在流式模式下也是分 chunk 的。
                        # 简单方案：在最后追加一个包含 tool_calls 的 chunk
                        fix_chunk = {
                            "id": all_chunks[0]["id"],
                            "object": "chat.completion.chunk",
                            "created": all_chunks[0]["created"],
                            "model": request.model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "content": remaining,
                                        "tool_calls": tool_calls,
                                    },
                                    "finish_reason": "stop",
                                }
                            ],
                        }
                        yield f"data: {json.dumps(fix_chunk, ensure_ascii=False)}\n\n"

                yield "data: [DONE]\n\n"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _, error_payload = error_details(exc)
                yield f"data: {json.dumps(error_payload, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    else:
        result = await ds_client.chat_non_stream(prompt, request.model)
        # 尝试解析 tool_calls
        content = result["choices"][0]["message"]["content"]
        remaining, tool_calls = try_parse_tool_calls(content)
        if tool_calls:
            result["choices"][0]["message"]["content"] = remaining or ""
            result["choices"][0]["message"]["tool_calls"] = tool_calls
        return JSONResponse(content=result)


@app.get("/health")
async def health():
    return {"status": "ok", "proxy": PROXY_URL}


# =============================================================================
# 入口
# =============================================================================

if __name__ == "__main__":
    import uvicorn
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run(app, host=host, port=port)
