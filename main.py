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

import os
import uuid
import time
import json
import asyncio
from typing import Optional, AsyncGenerator
from contextlib import asynccontextmanager

import hmac

import httpx
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.responses import StreamingResponse, JSONResponse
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


def _load_api_keys() -> set[str]:
    """从环境变量读取允许的 API keys（逗号分隔）。未设置则表示不启用鉴权。"""
    raw = os.environ.get("API_KEYS") or os.environ.get("API_KEY") or ""
    return {k.strip() for k in raw.split(",") if k.strip()}


# 允许的 API keys。为空时保持向后兼容（不鉴权）。
API_KEYS: set[str] = _load_api_keys()

# CORS 允许的来源（逗号分隔）。默认不添加任何 CORS 头，避免过度放开。
CORS_ALLOW_ORIGINS: list[str] = [
    o.strip() for o in os.environ.get("CORS_ALLOW_ORIGINS", "").split(",") if o.strip()
]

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
        resp.raise_for_status()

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
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            raise RuntimeError(f"Nonce refresh failed: {data}")
        return data["data"]["nonce"]

    async def _cache_message(
        self, message: str, nonce: str, bot_id: str,
        session_id: str, conversation_uuid: str,
    ) -> str:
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
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            if data.get("data", {}).get("code") == "nonce_failure_cache_sse":
                new_nonce = await self._refresh_nonce(bot_id)
                return await self._cache_message(
                    message, new_nonce, bot_id, session_id, conversation_uuid
                )
            raise RuntimeError(f"Cache message failed: {data}")
        return data["data"]["cache_key"]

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
            cache_key = await self._cache_message(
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
        buffer = ""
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
            response.raise_for_status()
            async for chunk in response.aiter_text():
                buffer += chunk
                while "\n\n" in buffer:
                    event, buffer = buffer.split("\n\n", 1)
                    lines = event.strip().split("\n")
                    data_lines = [l[6:] for l in lines if l.startswith("data: ")]
                    if not data_lines:
                        continue
                    data = "\n".join(data_lines)
                    if data == "[DONE]":
                        continue
                    try:
                        parsed = json.loads(data)
                    except json.JSONDecodeError:
                        continue

                    delta = parsed.get("delta", "")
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
            cache_key = await self._cache_message(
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
        buffer = ""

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
            response.raise_for_status()
            async for chunk in response.aiter_text():
                buffer += chunk
                while "\n\n" in buffer:
                    event, buffer = buffer.split("\n\n", 1)
                    lines = event.strip().split("\n")
                    data_lines = [l[6:] for l in lines if l.startswith("data: ")]
                    if not data_lines:
                        continue
                    data = "\n".join(data_lines)
                    if data == "[DONE]":
                        break
                    try:
                        parsed = json.loads(data)
                        full_text += parsed.get("delta", "")
                    except json.JSONDecodeError:
                        continue

        # 空响应检测：deepseek.fr 偶发限流/故障会返回空流
        if not full_text.strip():
            raise RuntimeError(
                "deepseek.fr returned empty response — "
                "the upstream server may be rate-limiting, overloaded, or the "
                "session/nonce expired. Retry in a few seconds."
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
    print(f"[DeepSeek Proxy] Starting (proxy configured: {bool(PROXY_URL)}, "
          f"auth enabled: {bool(API_KEYS)})")
    yield
    await ds_client.close()
    print("[DeepSeek Proxy] Shut down.")

app = FastAPI(
    title="DeepSeek.fr OpenAI-Compatible Proxy",
    description="Reverse-engineered proxy for deepseek.fr V4-Flash & V4-Pro",
    version="1.1.0",
    lifespan=lifespan,
)

if CORS_ALLOW_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ALLOW_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

# ---------------------------------------------------------------------------
# 鉴权
# ---------------------------------------------------------------------------

_bearer_scheme = HTTPBearer(auto_error=False)


async def require_api_key(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer_scheme),
) -> None:
    """校验 Authorization: Bearer <key>。未配置 API_KEYS 时跳过鉴权（向后兼容）。"""
    if not API_KEYS:
        return
    token = credentials.credentials if credentials else None
    if not token or not any(hmac.compare_digest(token, k) for k in API_KEYS):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "Bearer"},
        )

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
            continue

    return text, None


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------

@app.get("/v1/models", dependencies=[Depends(require_api_key)])
async def list_models():
    """列出可用模型。"""
    models = [
        ModelInfo(id="deepseek-v4-flash"),
        ModelInfo(id="deepseek-chat"),
        ModelInfo(id="deepseek-v4-pro"),
        ModelInfo(id="deepseek-reasoner"),
    ]
    return {"object": "list", "data": models}


@app.post("/v1/chat/completions", dependencies=[Depends(require_api_key)])
async def chat_completions(request: ChatCompletionRequest):
    """OpenAI 兼容的聊天补全端点。"""
    if not request.messages:
        raise HTTPException(status_code=400, detail="messages is required")

    # 检查是否有 user 消息
    has_user = any(msg.role == "user" for msg in request.messages)
    if not has_user:
        raise HTTPException(status_code=400, detail="At least one user message is required")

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
                content_chunks_received = False
                for ch in all_chunks:
                    delta = ch.get("choices", [{}])[0].get("delta", {})
                    text = delta.get("content", "")
                    if text:
                        content_chunks_received = True
                    full_text += text

                # 空响应检测：deepseek.fr 偶发限流/故障会返回空流
                if not content_chunks_received and not full_text.strip():
                    error_payload = {
                        "error": {
                            "message": (
                                "deepseek.fr returned empty response — "
                                "the upstream server may be rate-limiting, "
                                "overloaded, or the session/nonce expired. "
                                "Retry in a few seconds."
                            ),
                            "type": "upstream_empty_response",
                        }
                    }
                    yield f"data: {json.dumps(error_payload, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                    return

                remaining, tool_calls = try_parse_tool_calls(full_text)
                if tool_calls:
                    # 替换最后一个 finish chunk，添加 tool_calls
                    # 找到最后一个 chunk（finish_reason=stop 的那个）
                    if all_chunks:
                        last_idx = len(all_chunks) - 1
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
            except Exception as e:
                print(f"[DeepSeek Proxy] stream error: {e!r}")
                error_payload = {
                    "error": {
                        "message": "Upstream request failed. Retry in a few seconds.",
                        "type": "internal_error",
                    }
                }
                yield f"data: {json.dumps(error_payload)}\n\n"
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
    return {"status": "ok", "proxy_configured": bool(PROXY_URL)}


# =============================================================================
# 入口
# =============================================================================

if __name__ == "__main__":
    import uvicorn
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run(app, host=host, port=port)
