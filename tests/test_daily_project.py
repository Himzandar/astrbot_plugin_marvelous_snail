"""签到汇总使用合成数据，不连接游戏接口或消息平台。"""

import unittest
from unittest.mock import AsyncMock, Mock

from astrbot_plugin_marvelous_snail.core.signin_summary import (
    SUMMARY_DETAIL_MODES,
    build_role_summary_record,
    build_signin_summary,
    build_user_summary_record,
)

REPO = "https://github.com/Himzandar/astrbot_plugin_marvelous_snail"


class DailySummaryTest(unittest.IsolatedAsyncioTestCase):
    def test_public_details_and_links(self):
        """群聊各明细模式都只发布白名单状态及固定项目链接。"""
        from astrbot_plugin_marvelous_snail.core.plugin_base import (
            SIGNIN_SUMMARY_MAX_LINES,
            SIGNIN_SUMMARY_TEXT_MAX_CHARS,
            MarvelousSnailPluginBase,
        )

        qq = "9" * 8
        marker = "private-example"
        records = [
            build_role_summary_record(
                qq,
                marker,
                "failed",
                marker,
                {
                    "failed_count": 1,
                    "failed_gifts": [marker],
                    "failed_reasons": [marker],
                },
            )
            for _ in range(50)
        ]
        users = [build_user_summary_record(qq, 50, 0, 50, records)]
        for mode in SUMMARY_DETAIL_MODES:
            with self.subTest(mode=mode):
                text = build_signin_summary(
                    records=records,
                    users=users,
                    stats={},
                    detail_mode=mode,
                    markdown=False,
                    group_safe=True,
                    include_binding_notice=True,
                )
                self.assertNotIn(qq, text)
                self.assertNotIn(marker, text)
                self.assertIn("QQ ***999 · 角色 1", text)
                self.assertIn("签到失败 · 礼包失败", text)
                self.assertEqual(text.count("https://"), 1)
                self.assertEqual(text.count("Star"), 1)
                chunks = MarvelousSnailPluginBase._split_markdown_chunks(
                    Mock(),
                    text,
                    SIGNIN_SUMMARY_MAX_LINES,
                    SIGNIN_SUMMARY_TEXT_MAX_CHARS,
                )
                self.assertGreater(len(chunks), 1)
                self.assertEqual(
                    chunks[-1].splitlines()[-1], f"⭐ 欢迎点 Star、提建议！ {REPO}"
                )
                self.assertLess(text.index("账号绑定已恢复"), text.index("Star"))
        self.assertEqual(records[0]["role"], marker)
        self.assertEqual(users[0]["qq"], qq)

    async def test_daily_delivery(self):
        """混合推送不串用私聊明细，关闭推送时不产生消息。"""
        from astrbot_plugin_marvelous_snail.core.account_feature import (
            AccountFeatureMixin,
        )

        group = "demo:GroupMessage:group"
        private = "demo:FriendMessage:admin"
        unknown = "demo:other:test"
        plugin = Mock()
        missing = Mock(stem="8" * 8)
        missing.exists.return_value = False
        plugin._prepare_scheduled_user_files.return_value = (
            [private, group, group, unknown],
            [missing],
        )
        plugin.scheduler.get_job.return_value = None
        settings = {"enabled": True, "include_reward_image": False}
        plugin._get_signin_notification_settings.return_value = settings
        plugin._send_binding_pause_notice = AsyncMock()
        send = AsyncMock(return_value={})
        plugin._send_signin_summary_to_targets = send
        await AccountFeatureMixin._auto_sign_in_once(plugin)
        delivered = {}
        for call in send.await_args_list:
            targets, body = call.args
            self.assertIn("账号绑定已恢复", body)
            self.assertEqual(body.count("https://"), 1)
            self.assertTrue(body.endswith(f"⭐ 欢迎点 Star、提建议！ {REPO}"))
            for target in targets:
                self.assertNotIn(target, delivered)
                delivered[target] = body
        self.assertIn(missing.stem, delivered[private])
        for target in (group, unknown):
            self.assertNotIn(missing.stem, delivered[target])
            self.assertNotIn("未找到绑定数据文件", delivered[target])
        settings["enabled"] = False
        send.reset_mock()
        await AccountFeatureMixin._auto_sign_in_once(plugin)
        send.assert_not_awaited()
