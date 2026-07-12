# DeepSeek.fr → OpenAI API 代理

> 逆向 [deepseek.fr](https://deepseek.fr) 的 **V4-Flash** 与 **V4-Pro** 模型，提供 **OpenAI API 格式完全兼容** 的中转服务。支持流式/非流式、多轮对话、Tool Calling。

> ⚠️ deepseek.fr 非 DeepSeek 官方网站，请谨慎使用。

---

[![Deploy with Vercel](https://vercel.com/button)](https://vercel.com/new/import?s=https://github.com/t479842598/deepseek-fr-2api)
[![Deploy to Cloudflare Workers](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/t479842598/deepseek-fr-2api)

> **Vercel** 一键部署开箱即用。**Cloudflare Workers** 需要 JS 适配层（Python 不原生支持），推荐优先使用 Vercel。

---

## 目录

- [模型映射](#模型映射)
- [部署方式](#部署方式)
  - [方式一：Vercel 一键部署（推荐）](#方式一vercel-一键部署推荐)
  - [方式二：Cloudflare Workers](#方式二cloudflare-workers)
  - [方式三：Docker 部署](#方式三docker-部署)
  - [方式四：直接运行](#方式四直接运行)
- [API 文档](#api-文档)
- [客户端接入](#客户端接入)
- [架构说明](#架构说明)
- [常见问题](#常见问题)
- [免责声明](#免责声明)

---

## 模型映射

| 模型 ID | 别名 | 对应模型 | bot_id | post_id |
|---------|------|---------|--------|---------|
| `deepseek-v4-flash` | `deepseek-chat` | V4-Flash（快速） | `27645` | `27569` |
| `deepseek-v4-pro` | `deepseek-reasoner` | V4-Pro（高级） | `27647` | `27616` |

---

## 部署方式

### 方式一：Vercel 一键部署（推荐）

免费、无需服务器、自动 HTTPS、全球 CDN。**已锁定美国区域（iad1）** 以确保能正常访问 deepseek.fr。

#### 1. Fork / 克隆仓库

```bash
git clone https://github.com/t479842598/deepseek-fr-2api.git
cd deepseek-fr-2api
```

#### 2. 部署到 Vercel

**方法 A：Vercel CLI（推荐）**

```bash
# 安装 Vercel CLI
npm i -g vercel

# 登录
vercel login

# 部署（在项目根目录执行）
vercel --prod
```

**方法 B：Vercel 网页端**

1. 打开 [vercel.com/new](https://vercel.com/new)
2. Import 你的 GitHub 仓库 `t479842598/deepseek-fr-2api`
3. Framework 选择 **Other**
4. Root Directory 留空，直接点 **Deploy**
5. 部署完成后在 Settings → Functions 里确认 Region 为 **Washington, D.C., USA (iad1)**

> `vercel.json` 中已配置 `"regions": ["iad1"]`，Vercel 会自动将函数部署到美东。deepseek.fr 只允许美国 IP 访问，其他区域会被屏蔽。

#### 3. 设置环境变量（可选）

在 Vercel Dashboard → Settings → Environment Variables：

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `PROXY_URL` | HTTP 代理地址（如需通过代理访问 deepseek.fr） | — |

#### 4. 使用

部署完成后你会得到一个域名，例如 `https://your-project.vercel.app`。

```bash
# 测试
curl https://your-project.vercel.app/health
# → {"status":"ok","proxy_configured":false}

curl https://your-project.vercel.app/v1/models
# → {"object":"list","data":[...]}
```

> **Vercel 注意：** Serverless 函数有 10 秒超时（Pro 版 60 秒）。流式响应在 Vercel 上是边收边转发的，可以工作；但如果 deepseek.fr 响应太慢，可能会触发超时。

---

### 方式二：Cloudflare Workers

> ⚠️ Cloudflare Workers **不原生支持 Python** FastAPI。点上方按钮会创建一个 JS Worker 模板，需要编写 JS 适配代码。推荐优先使用 Vercel 或 Docker。

如果你熟悉 Cloudflare Workers（JS），可以：

1. 点上方 **Deploy to Cloudflare Workers** 按钮
2. 在 Cloudflare Dashboard 中编辑 Worker 代码
3. 写一个简单的 JS `fetch` 代理，将请求转发到 deepseek.fr 的 AJAX 端点
4. 核心逻辑与 `main.py` 相同：获取 nonce → 缓存消息 → 连接 SSE → 格式转换

**简化版 Cloudflare Worker 示例（需自行扩展）：**

```js
export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/v1/models") {
      return Response.json({
        object: "list",
        data: [
          { id: "deepseek-v4-flash", object: "model", owned_by: "deepseek" },
          { id: "deepseek-v4-pro", object: "model", owned_by: "deepseek" },
        ],
      });
    }
    // chat/completions 需完整实现 nonce/cache/SSE 流程
    return new Response("See repo for full implementation", { status: 501 });
  },
};
```

> 完整 Worker 实现请参考 `main.py` 的三步调用流程。如果你需要开箱即用，请使用 **Vercel** 或 **Docker**。

---

### 方式三：Docker 部署

适合有 VPS 的用户，无超时限制。

```bash
# 克隆仓库
git clone https://github.com/t479842598/deepseek-fr-2api.git
cd deepseek-fr-2api

# 构建并启动
docker compose up -d --build

# 查看日志
docker compose logs -f
```

服务默认监听 `127.0.0.1:9000`，映射到容器内的 `8080`。

**自定义端口：**

修改 `docker-compose.yml`：

```yaml
ports:
  - "0.0.0.0:8080:8080"  # 改为公网可访问
```

**使用代理：**

```yaml
environment:
  - PORT=8080
  - HOST=0.0.0.0
  - PROXY_URL=http://your-proxy:7890
```

---

### 方式四：直接运行

```bash
# 前置：Python 3.12+、pip
git clone https://github.com/t479842598/deepseek-fr-2api.git
cd deepseek-fr-2api

# 安装依赖
pip install -r requirements.txt

# 启动（默认端口 8080）
python main.py

# 指定端口和代理
PORT=9000 PROXY_URL=http://127.0.0.1:7890 python main.py
```

---

## API 文档

### `GET /v1/models`

列出可用模型。

```json
{
  "object": "list",
  "data": [
    {"id": "deepseek-v4-flash", "object": "model", "owned_by": "deepseek"},
    {"id": "deepseek-chat", "object": "model", "owned_by": "deepseek"},
    {"id": "deepseek-v4-pro", "object": "model", "owned_by": "deepseek"},
    {"id": "deepseek-reasoner", "object": "model", "owned_by": "deepseek"}
  ]
}
```

### `POST /v1/chat/completions`

OpenAI 格式完全兼容的聊天补全。

**请求参数：**

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `model` | string | ✅ | 模型 ID 或别名 |
| `messages` | array | ✅ | 消息列表，支持 system/user/assistant/tool |
| `stream` | boolean | — | `true` 开启 SSE 流式，默认 `false` |
| `tools` | array | — | 工具定义（通过 prompt 注入模拟） |
| `tool_choice` | object | — | 强制指定工具 |

**非流式响应：**

```json
{
  "id": "chatcmpl-xxx",
  "object": "chat.completion",
  "created": 1700000000,
  "model": "deepseek-v4-flash",
  "choices": [{
    "index": 0,
    "message": {"role": "assistant", "content": "Hello!"},
    "finish_reason": "stop"
  }],
  "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
}
```

**Tool Calling 响应：**

```json
{
  "choices": [{
    "message": {
      "role": "assistant",
      "content": "",
      "tool_calls": [{
        "id": "call_xxx",
        "type": "function",
        "function": {"name": "get_weather", "arguments": "{\"city\":\"Beijing\"}"}
      }]
    },
    "finish_reason": "stop"
  }]
}
```

**流式响应（SSE）：**

```
data: {"id":"chatcmpl-xxx","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Hello"},"finish_reason":null}]}

data: {"id":"chatcmpl-xxx","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: [DONE]
```

**错误响应：**

```json
{"detail": "messages is required"}
{"detail": "At least one user message is required"}
{"detail": "Unknown model: xxx"}
```

### `GET /health`

```json
{"status": "ok", "proxy_configured": false}
```

---

## 客户端接入

### Python（OpenAI SDK）

```python
from openai import OpenAI

client = OpenAI(
    api_key="sk-any",  # 不需要真实 key
    base_url="https://your-project.vercel.app/v1"  # 替换为你的地址
)

# 非流式
response = client.chat.completions.create(
    model="deepseek-v4-flash",
    messages=[{"role": "user", "content": "Hello!"}]
)
print(response.choices[0].message.content)

# 流式
for chunk in client.chat.completions.create(
    model="deepseek-v4-pro",
    messages=[{"role": "user", "content": "说个笑话"}],
    stream=True
):
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")

# Tool Calling
response = client.chat.completions.create(
    model="deepseek-v4-flash",
    messages=[{"role": "user", "content": "北京天气怎么样？"}],
    tools=[{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "获取天气",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"]
            }
        }
    }],
    tool_choice={"type": "function", "function": {"name": "get_weather"}}
)
if response.choices[0].message.tool_calls:
    for tc in response.choices[0].message.tool_calls:
        print(f"Tool: {tc.function.name}, Args: {tc.function.arguments}")
```

### 接入各类 LLM 客户端

| 客户端 | 配置方式 |
|--------|---------|
| **Open WebUI** | Settings → Connections → OpenAI API → 填入 `https://你的域名/v1`，API Key 任意 |
| **LobeChat** | 添加 OpenAI 兼容服务商 → 填入你的地址和任意 key |
| **ChatBox** | 设置 → 模型提供者 → OpenAI 兼容 → 填入地址 |
| **One API / New API** | 渠道 → 类型选择 OpenAI 兼容 → 填入地址 |
| **Cherry Studio** | 设置 → 添加提供商 → OpenAI 兼容 |

---

## 架构说明

```
客户端 (任意)
    │  POST /v1/chat/completions
    ▼
本代理 (FastAPI)
    │  1. 构建 prompt（拼接 messages + tools）
    │  2. POST aipkit_get_frontend_chat_nonce   → 获取 nonce
    │  3. POST aipkit_cache_sse_message         → 缓存消息，获得 cache_key
    │  4. GET  aipkit_frontend_chat_stream (SSE) → 接收增量文本
    │  5. 格式转换 → OpenAI chunk / completion
    ▼
deepseek.fr (WordPress + AIPKit)
```

**逆向核心端点：**

| # | 方法 | Action | 说明 |
|---|------|--------|------|
| 1 | POST | `aipkit_get_frontend_chat_nonce` | 获取会话 nonce |
| 2 | POST | `aipkit_cache_sse_message` | 缓存用户消息 |
| 3 | GET | `aipkit_frontend_chat_stream` | SSE 流式响应 |

---

## 常见问题

### Q: 为什么必须部署在美国？

deepseek.fr 会检查访问 IP 的地理位置。非美国 IP 会被拒绝或重定向。Vercel 的 `vercel.json` 中 `"regions": ["iad1"]` 确保函数运行在美东。

### Q: Vercel 免费版够用吗？

够用。免费版每月 100GB 带宽、100 万次函数调用。但注意函数超时 10 秒，长回复可能被截断。建议升级 Pro（60 秒超时）或用 Docker 自建。

### Q: 支持 Tool Calling 吗？

**有限支持。** deepseek.fr 后端没有原生工具调用。本代理通过 prompt 注入 + JSON 解析来模拟：

1. 将 `tools` 定义转成自然语言指令追加到 prompt
2. 如果模型回复中包含 `{"tool_calls": [...]}` JSON，自动解析为 OpenAI 标准格式
3. 实际效果依赖模型本身是否遵循指令

### Q: 需要 API Key 吗？

默认不需要（填任意字符串即可，兼容 OpenAI SDK 的格式要求）。

**但公网部署强烈建议开启鉴权**，否则任何人拿到你的地址都能免费调用、滥用上游。设置环境变量 `API_KEYS`（多个用逗号分隔）即可开启：

```bash
API_KEYS=sk-your-secret-key python main.py
```

开启后，请求必须携带 `Authorization: Bearer sk-your-secret-key`（OpenAI SDK 的 `api_key` 参数即会带上）。未设置 `API_KEYS` 时保持原有的免鉴权行为，向后兼容。

### Q: 如何配置 CORS（浏览器直连）？

默认不返回任何 CORS 头。若需要浏览器前端直连，设置 `CORS_ALLOW_ORIGINS` 为具体来源（逗号分隔），**不要使用 `*`**：

```bash
CORS_ALLOW_ORIGINS=https://chat.example.com python main.py
```

### Q: 支持多轮对话吗？

支持。每次请求时传入完整 `messages` 历史（含 system/user/assistant/tool）即可。代理会自动拼接对话上下文。

### Q: "empty final answer blocked" 是什么？

这不是代理的报错，是上游网关（One API / New API 等）的提示。表示 deepseek.fr 返回了空响应（限流/故障），代理检测到后会返回错误。等几秒重试即可。

---

## 免责声明

本项目仅供学习研究和本地开发调试使用。请遵守 [deepseek.fr](https://deepseek.fr) 及 [deepseek.com](https://deepseek.com) 的服务条款。作者不对使用本项目产生的任何问题承担责任。

---

## License

MIT
