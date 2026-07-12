import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from main import DeepSeekClient, UpstreamError, app, ds_client


class DeepSeekClientErrorTests(unittest.IsolatedAsyncioTestCase):
    def test_invalid_sse_json_is_propagated(self):
        with self.assertRaisesRegex(UpstreamError, "invalid JSON") as context:
            DeepSeekClient._parse_sse_payload("not-json")

        self.assertEqual(context.exception.error_type, "upstream_invalid_response")

    def test_upstream_sse_error_is_propagated(self):
        payload = json.dumps(
            {"error": {"code": "rate_limited", "message": "Try again later"}}
        )

        with self.assertRaisesRegex(UpstreamError, "Try again later") as context:
            DeepSeekClient._parse_sse_payload(payload)

        self.assertEqual(context.exception.error_type, "upstream_stream_error")

    async def test_nonce_failure_is_retried_only_once(self):
        request_count = 0

        async def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal request_count
            request_count += 1
            return httpx.Response(
                200,
                json={
                    "success": False,
                    "data": {"code": "nonce_failure_cache_sse"},
                },
            )

        client = DeepSeekClient()
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client._refresh_nonce = AsyncMock(return_value="refreshed-nonce")

        try:
            with self.assertRaisesRegex(UpstreamError, "refreshed nonce") as context:
                await client._cache_message(
                    "hello",
                    "stale-nonce",
                    "27645",
                    "session-id",
                    "conversation-id",
                )
        finally:
            await client.close()

        self.assertEqual(context.exception.error_type, "upstream_auth_error")
        self.assertEqual(request_count, 2)
        client._refresh_nonce.assert_awaited_once_with("27645")

    async def test_successful_nonce_retry_returns_the_refreshed_nonce(self):
        request_count = 0

        async def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal request_count
            request_count += 1
            if request_count == 1:
                return httpx.Response(
                    200,
                    json={
                        "success": False,
                        "data": {"code": "nonce_failure_cache_sse"},
                    },
                )
            return httpx.Response(
                200,
                json={"success": True, "data": {"cache_key": "cache-key"}},
            )

        client = DeepSeekClient()
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client._refresh_nonce = AsyncMock(return_value="refreshed-nonce")

        try:
            result = await client._cache_message(
                "hello",
                "stale-nonce",
                "27645",
                "session-id",
                "conversation-id",
            )
        finally:
            await client.close()

        self.assertEqual(result, ("cache-key", "refreshed-nonce"))
        client._refresh_nonce.assert_awaited_once_with("27645")


class ApiErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_stream_upstream_error_uses_openai_error_shape(self):
        error = UpstreamError("upstream rejected request", "upstream_auth_error")
        transport = httpx.ASGITransport(app=app)

        with patch.object(
            ds_client,
            "chat_non_stream",
            AsyncMock(side_effect=error),
        ):
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
            ) as client:
                response = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "deepseek-v4-flash",
                        "messages": [{"role": "user", "content": "hello"}],
                    },
                )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            response.json(),
            {
                "error": {
                    "message": "upstream rejected request",
                    "type": "upstream_auth_error",
                }
            },
        )

    async def test_stream_upstream_error_is_emitted_as_sse_error(self):
        async def failing_stream(_message: str, _model: str):
            raise UpstreamError("invalid stream payload", "upstream_invalid_response")
            yield

        transport = httpx.ASGITransport(app=app)
        with patch.object(ds_client, "chat_stream", failing_stream):
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
            ) as client:
                response = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "deepseek-v4-flash",
                        "messages": [{"role": "user", "content": "hello"}],
                        "stream": True,
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertIn('"type": "upstream_invalid_response"', response.text)
        self.assertTrue(response.text.endswith("data: [DONE]\n\n"))


if __name__ == "__main__":
    unittest.main()
