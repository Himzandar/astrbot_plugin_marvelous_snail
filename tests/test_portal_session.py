"""网页绑定接口稳定性回归：连接复用、超时重试、并发跳过。

对应线上告警 `core.web_binding:93` 网页绑定接口 pending 请求失败（异常消息为空）。
用 AstrBot 的解释器在隔离副本里跑：

    PYTHONPATH=<iso> python -B -m unittest astrbot_plugin_marvelous_snail.tests.test_portal_session -v
"""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

import aiohttp

from astrbot_plugin_marvelous_snail.core import web_binding
from astrbot_plugin_marvelous_snail.core.web_binding import WebBindingMixin


class Plugin(WebBindingMixin):
    """只装配网页绑定所需的最小状态。"""

    def __init__(self):
        self.config = {
            "web_portal_url": "https://portal.invalid/",
            "web_portal_sync_token": "test-only-not-a-real-token",
        }
        self.headers = {"cookie": "test-only=not-a-real-cookie"}
        self._auto_sign_progress = {}


class FakeResponse:
    def __init__(self, status=200, body='{"items": []}'):
        self.status = status
        self._body = body

    async def text(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class FakeSession:
    """按脚本回放响应，并统计请求次数。"""

    def __init__(self, script=None):
        self.script = list(script or [])
        self.calls = 0
        self.closed = False

    def _next(self):
        self.calls += 1
        step = self.script.pop(0) if self.script else None
        if isinstance(step, BaseException):
            raise step
        return FakeResponse() if step is None else step

    def get(self, url, **kwargs):
        return self._next()

    def post(self, url, **kwargs):
        return self._next()

    async def close(self):
        self.closed = True


class PortalSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = Plugin()

    async def asyncTearDown(self):
        await self.plugin.close_portal_session()

    def _use_fake_session(self, script=None):
        session = FakeSession(script)
        self.plugin._portal_session = session
        return session

    def _capture_warnings(self):
        """AstrBot 的 logger 不是标准 logging.Logger，不能用 assertLogs。"""
        return patch.object(web_binding.logger, "warning")

    async def test_session_is_created_once_and_reused(self):
        """多次轮询只允许新建一个 ClientSession，其余全部复用。"""
        created = []
        real_session_cls = aiohttp.ClientSession

        def factory(**kwargs):
            session = real_session_cls(**kwargs)
            created.append(session)
            return session

        with patch.object(real_session_cls, "get", return_value=FakeResponse()) as get:
            with patch.object(aiohttp, "ClientSession", side_effect=factory):
                for _ in range(5):
                    result = await self.plugin._portal_request("GET", "pending")
                    self.assertEqual(result, {"items": []})

        self.assertEqual(get.call_count, 5)
        self.assertEqual(len(created), 1, "连接池被重复创建，TLS 握手不会减少")
        self.assertFalse(created[0].closed)

    async def test_timeout_is_retried_once(self):
        """一次握手超时（TimeoutError 消息为空）后重试应成功。"""
        session = self._use_fake_session([asyncio.TimeoutError(), FakeResponse()])
        with self._capture_warnings() as warn:
            payload = await self.plugin._portal_request("GET", "pending")
        self.assertEqual(payload, {"items": []})
        self.assertEqual(session.calls, 2)
        self.assertEqual(warn.call_count, 1)

    async def test_error_log_carries_exception_type(self):
        """重试仍失败时日志必须带异常类型，不能留空消息。"""
        self._use_fake_session([asyncio.TimeoutError(), asyncio.TimeoutError()])
        with self._capture_warnings() as warn:
            payload = await self.plugin._portal_request("GET", "pending")
        self.assertIsNone(payload)
        joined = "\n".join(str(call.args[0]) for call in warn.call_args_list)
        self.assertIn("TimeoutError", joined)
        self.assertIn("第 2/2 次", joined)
        # 旧实现只插值 exc，日志里是“请求失败: ”；这里必须不是空尾巴
        self.assertFalse(joined.rstrip().endswith("请求失败:"))
        self.assertFalse(joined.rstrip().endswith("："))

    async def test_post_is_not_retried(self):
        """ack/result 是写操作，只发一次，避免重复落库。"""
        session = self._use_fake_session([asyncio.TimeoutError(), FakeResponse()])
        with self._capture_warnings():
            payload = await self.plugin._portal_request(
                "POST", "ack", json_body={"request_id": "r1"}
            )
        self.assertIsNone(payload)
        self.assertEqual(session.calls, 1)

    async def test_http_error_is_not_retried(self):
        session = self._use_fake_session([FakeResponse(400, "bad"), FakeResponse()])
        with self._capture_warnings():
            payload = await self.plugin._portal_request("GET", "pending")
        self.assertIsNone(payload)
        self.assertEqual(session.calls, 1)

    async def test_sync_skips_while_previous_round_still_running(self):
        """上一轮还在等网络时本轮直接跳过，不再叠加 skipped 告警。"""
        lock = self.plugin._get_web_sync_lock()
        async with lock:
            self.assertEqual(await self.plugin.sync_web_bindings(), 0)

    async def test_close_portal_session_is_idempotent(self):
        session = self._use_fake_session()
        await self.plugin.close_portal_session()
        self.assertTrue(session.closed)
        await self.plugin.close_portal_session()
        self.assertIsNone(getattr(self.plugin, "_portal_session", None))

    async def test_connector_is_keepalive_friendly(self):
        session = self.plugin._get_portal_session()
        try:
            self.assertEqual(
                session.connector.limit_per_host, web_binding.PORTAL_CONNECTION_LIMIT
            )
            self.assertEqual(
                session.timeout.connect, web_binding.PORTAL_CONNECT_TIMEOUT_SECONDS
            )
            self.assertLess(
                web_binding.PORTAL_TOTAL_TIMEOUT_SECONDS,
                web_binding.PORTAL_KEEPALIVE_SECONDS,
            )
            # 总超时必须短于轮询周期余量，否则一轮慢请求会挤掉下一轮
            self.assertLess(web_binding.PORTAL_TOTAL_TIMEOUT_SECONDS, 20)
        finally:
            await self.plugin.close_portal_session()


if __name__ == "__main__":
    unittest.main()
