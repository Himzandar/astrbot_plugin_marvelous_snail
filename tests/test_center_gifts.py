"""以合成数据测试充值中心赠礼并入角色签到。"""

import asyncio
import copy
import json
import random
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from astrbot_plugin_marvelous_snail.core import center_gifts as service
from astrbot_plugin_marvelous_snail.core.admin_page import (
    SnailAdminPageController,
    SnailAdminPageService,
)
from astrbot_plugin_marvelous_snail.core.center_api import (
    CENTER,
    DAILY,
    GIFTS,
    ROLES,
    SHARE,
    SIGN,
    CenterClient,
    CenterError,
    LoginExpired,
    parse_show,
)
from astrbot_plugin_marvelous_snail.core.center_gifts import (
    AUTH_EXPIRES_FIELD,
    AUTH_FIELD,
    AUTH_TTL_SECONDS,
    authorization_active,
)
from astrbot_plugin_marvelous_snail.core.plugin_base import MarvelousSnailPluginBase
from astrbot_plugin_marvelous_snail.core.utils import decrypt_data, encrypt_data

USER = "123456"
SECRET = "synthetic-only"
KEY = "local-demo"
ROLE = {
    "role_id": "demo",
    "os": "android",
    "dist_id": 4,
    "dist_name": "服",
    "nickname": "演示",
}


def enc(text):
    return encrypt_data(text, KEY)


def role_record(game="39", role_id="demo", name="演示", server_id="101"):
    return {
        "game_id": game,
        "official_setting_id": "2" if game == "39" else "1",
        "role_id": role_id,
        "os": "android",
        "role_name": name,
        "server_id": server_id,
        "server_name": "演示区服",
    }


def product(name, code, limit):
    return {
        "id": code,
        "price": "0",
        "total_price": 0,
        "points": "0",
        "quantity": 1,
        "exchange_level": 0,
        "limit_type": limit,
        "stock": 1,
        "game_stock": 1,
        "type": 3,
        "name": "localized",
        "i18n": {"zh-cn": {"config": {"localized": name}}},
    }


def listing(*products, game="39"):
    return {
        "list": [
            {
                "game_id": int(game),
                "id": 2 if game == "39" else 1,
                "status": 1,
                "category_related_list": [
                    {"game_pay_official_prop": list(products)}
                ],
                "suspension_quantity": 1,
                "suspension_status": 1,
                "suspension_stock": 0,
                "suspension_button_img": "icon",
                "suspension_fb_is_share": 2,
                "suspension_link": "synthetic",
            }
        ]
    }


class ContractTest(unittest.IsolatedAsyncioTestCase):
    def test_no_paid_or_unknown(self):
        p = product(SIGN, 1, 5)
        for k, v in (
            ("price", 1),
            ("price", False),
            ("price", None),
            ("points", "5"),
            ("total_price", 3),
            ("exchange_level", 1),
            ("name", "其它"),
            ("limit_type", 1),
            ("quantity", -1),
            ("id", ""),
            ("type", 2),
        ):
            with self.subTest(k=k, v=v):
                self.assertNotIn(SIGN, parse_show(listing({**p, k: v}), "39"))
        self.assertNotIn(SIGN, parse_show(listing(p, p), "39"))
        self.assertFalse(
            parse_show(listing({**p, "game_stock": 0}), "39")[SIGN].available
        )
        empty = listing()
        empty["list"][0]["suspension_status"] = 0
        self.assertEqual(parse_show(empty, "39"), {})
        empty["list"][0].update(suspension_status=1, suspension_stock=1)
        self.assertFalse(parse_show(empty, "39")[SHARE].available)

    async def test_wire(self):
        payload = listing(product(SIGN, 42, 5))
        payload["list"][0].update(game_id=26, id=1)
        session = Mock()
        client = CenterClient(session, SECRET)
        with patch.object(client, "_request", new_callable=AsyncMock) as send:
            send.return_value = {"data": [{"game_id": 26, "role_list": [ROLE]}]}
            role = (await client.roles())[("26", "demo")]
            self.assertEqual(send.await_args.args, ("GET", ROLES))
            self.assertEqual(role["server_id"], "4")
            self.assertEqual(role["official_setting_id"], "1")
            send.return_value = payload
            gifts = await client.show(role)
            self.assertEqual(send.await_args.args, ("GET", CENTER + "/show/26"))
            send.return_value = True
            await client.claim(role, gifts[SIGN])
            send.assert_awaited_with(
                "POST", CENTER + "/pack", data={**role, "product_id": "42"}
            )
            await client.claim(role, gifts[SHARE])
            send.assert_awaited_with("POST", CENTER + "/suspension", data=role)

    async def test_transport(self):
        session = Mock()
        session.request.return_value = AsyncMock()
        response = session.request.return_value.__aenter__.return_value
        response.status = 200
        client = CenterClient(session, SECRET)
        for code, error in [
            (401, LoginExpired),
            (500, CenterError),
            (None, CenterError),
        ]:
            response.json.return_value = {"code": code, "message": SECRET}
            with self.assertRaises(error) as exc:
                await client.roles()
            self.assertNotIn(SECRET, str(exc.exception))
            self.assertFalse(session.request.call_args.kwargs["allow_redirects"])
        session.request.reset_mock()
        session.request.side_effect = TimeoutError()
        with self.assertRaises(CenterError):
            await client.claim(ROLE, parse_show(listing(), "39")[SHARE])
        self.assertEqual(session.request.call_count, 1)


class FakePlugin(MarvelousSnailPluginBase):
    """只初始化角色记录读写、加解密和礼包策略。"""

    def __init__(self, folder: Path):
        self.data_dir = folder
        self.plugin_dir = folder
        self.config = {"encryption_secret_key": KEY, "headers": "{}"}
        self.headers = {"x-synthetic": "1"}
        self._mode = "all"
        self._paused = False
        self._store = {
            USER: {
                "users": [
                    {
                        "account": enc("13800000001"),
                        "role_id": enc("demo"),
                        "info": "官服演示",
                        "game_id": "39",
                        "sign_status": {"state": "success", "message": "原有状态"},
                    },
                    {
                        "account": enc("13800000002"),
                        "role_id": enc("other"),
                        "info": "光子演示",
                        "game_id": "26",
                        "sign_status": {"state": "success", "message": "原有状态"},
                    },
                    {
                        "binding_type": "channel",
                        "platform": "bilibili",
                        "role_id": enc("channel"),
                        "role_name": enc("渠道演示"),
                        "info": "渠道演示",
                        "sign_status": {"state": "success", "message": "原有状态"},
                    },
                ],
                "num": 3,
            }
        }

    def _load_user_data(self, user_id):
        data = self._store.get(user_id)
        return copy.deepcopy(data) if data is not None else None

    def _save_user_data(self, user_id, data):
        self._store[user_id] = copy.deepcopy(data)
        return True

    def _encrypt_data(self, text):
        return encrypt_data(text, KEY)

    def _decrypt_data(self, token):
        return decrypt_data(token, KEY)

    def _get_signin_gift_mode(self):
        return self._mode

    def _binding_pause_message(self):
        return "签到任务正在执行" if self._paused else ""


class CenterTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.plugin = FakePlugin(Path(temp.name))
        self.center = self.plugin.center_gifts = service.CenterGifts(self.plugin)
        self.clock = self.enterContext(patch.object(service, "now"))
        self.clock.return_value = datetime(2026, 12, 26, 4, 59, tzinfo=service.CHINA)
        self.client = self.enterContext(
            patch.object(service, "CenterClient", autospec=True)
        ).return_value
        self.client.roles.return_value = {
            ("39", "demo"): role_record("39", "demo"),
            ("26", "other"): role_record("26", "other", "光子演示", "203"),
        }
        self.sign = product(SIGN, 1, 5)
        self.daily = product(DAILY, 2, 1)
        self.available = parse_show(listing(self.sign, self.daily), "39")
        claimed_page = listing(
            {**self.sign, "game_stock": 0, "stock": 0},
            {**self.daily, "game_stock": 0, "stock": 0},
        )
        claimed_page["list"][0]["suspension_stock"] = 1
        self.claimed = parse_show(claimed_page, "39")
        self.client.show.side_effect = [self.available, self.claimed]
        self.client.claim.return_value = True

    async def save(self, token="Bearer " + SECRET):
        return await self.center.handle(USER, "save", token)

    def users(self):
        return self.plugin._store[USER]["users"]

    async def test_save_encrypts_in_role_records_and_remove(self):
        result = await self.save()
        self.assertEqual(result["roles"], 2)
        self.assertNotIn(SECRET, str(result))
        users = self.users()
        self.assertTrue(users[0][AUTH_FIELD])
        self.assertTrue(users[1][AUTH_FIELD])
        self.assertNotIn(AUTH_FIELD, users[2])
        self.assertEqual(users[0][AUTH_FIELD], users[1][AUTH_FIELD])
        self.assertEqual(decrypt_data(users[0][AUTH_FIELD], KEY), SECRET)
        self.assertNotIn(SECRET, json.dumps(self.plugin._store, ensure_ascii=False))
        self.assertEqual(users[0]["info"], "官服演示")
        self.assertEqual(users[0]["sign_status"]["state"], "success")
        self.assertFalse((self.plugin.data_dir / "settings" / "center_gifts").exists())
        status = await self.center.handle(USER, "status")
        self.assertEqual(status["roles"], 2)
        removed = await self.center.handle(USER, "remove")
        self.assertEqual(removed["roles"], 0)
        self.assertIn("签到绑定保留", removed["message"])
        self.assertTrue(all(AUTH_FIELD not in user for user in self.users()))
        self.assertEqual(self.users()[0]["info"], "官服演示")
        self.assertEqual(self.users()[0]["sign_status"]["state"], "success")

    async def test_save_sets_27_day_expiry_and_remove_clears_it(self):
        now_ts = int(self.clock.return_value.timestamp())
        await self.save()
        users = self.users()
        for index in (0, 1):
            self.assertEqual(
                users[index][AUTH_EXPIRES_FIELD], now_ts + AUTH_TTL_SECONDS
            )
            self.assertTrue(authorization_active(users[index], now_ts))
            self.assertFalse(
                authorization_active(users[index], now_ts + AUTH_TTL_SECONDS)
            )
        self.assertEqual(AUTH_TTL_SECONDS, 27 * 24 * 60 * 60)
        await self.center.handle(USER, "remove")
        self.assertTrue(
            all(AUTH_EXPIRES_FIELD not in user for user in self.users())
        )

    async def test_expired_authorization_skips_claim_and_badge(self):
        await self.save()
        now_ts = int(self.clock.return_value.timestamp())
        users = self.users()
        users[0][AUTH_EXPIRES_FIELD] = now_ts - 1
        self.plugin._store[USER]["users"] = users
        self.client.roles.reset_mock()
        self.client.claim.reset_mock()
        self.assertIsNone(await self.center.claim_for_user(users[0]))
        self.client.roles.assert_not_awaited()
        self.client.claim.assert_not_called()
        status = await self.center.handle(USER, "status")
        self.assertEqual(status["roles"], 1)
        admin_service = SnailAdminPageService(self.plugin)
        self.assertFalse(
            admin_service._build_role_item(self.users()[0], 1)["center_authorized"]
        )
        self.assertTrue(
            admin_service._build_role_item(self.users()[1], 2)["center_authorized"]
        )

    async def test_cleanup_expired_removes_only_expired_and_extends_legacy(self):
        await self.save()
        now_ts = int(self.clock.return_value.timestamp())
        users = self.users()
        users[0][AUTH_EXPIRES_FIELD] = now_ts - 1
        users[1].pop(AUTH_EXPIRES_FIELD, None)
        self.plugin._store[USER]["users"] = users
        users_dir = self.plugin._get_user_dir()
        users_dir.mkdir(parents=True, exist_ok=True)
        (users_dir / f"{USER}.json").write_text("{}", encoding="utf-8")
        self.plugin._paused = True
        skipped = await self.center.cleanup_expired()
        self.assertEqual(skipped["skipped"], 1)
        self.plugin._paused = False
        result = await self.center.cleanup_expired()
        self.assertEqual(
            result, {"removed": 1, "extended": 1, "files": 1, "skipped": 0}
        )
        users = self.users()
        self.assertNotIn(AUTH_FIELD, users[0])
        self.assertNotIn(AUTH_EXPIRES_FIELD, users[0])
        self.assertTrue(users[1][AUTH_FIELD])
        self.assertEqual(users[1][AUTH_EXPIRES_FIELD], now_ts + AUTH_TTL_SECONDS)

    async def test_save_scope_and_invalid(self):
        self.client.roles.return_value = {
            ("26", "other"): role_record("26", "other", "光子演示", "203")
        }
        result = await self.save()
        self.assertEqual(result["roles"], 1)
        users = self.users()
        self.assertNotIn(AUTH_FIELD, users[0])
        self.assertTrue(users[1][AUTH_FIELD])
        self.assertNotIn(AUTH_FIELD, users[2])
        with self.assertRaises(CenterError):
            await self.save("short")
        self.assertEqual(decrypt_data(users[1][AUTH_FIELD], KEY), SECRET)
        self.client.roles.return_value = {("39", "missing"): role_record("39", "missing")}
        with self.assertRaises(CenterError):
            await self.save("Bearer other_synthetic_token")
        self.assertEqual(decrypt_data(self.users()[1][AUTH_FIELD], KEY), SECRET)
        self.plugin._paused = True
        with self.assertRaises(CenterError):
            await self.save()
        self.plugin._paused = False
        with self.assertRaises(CenterError):
            await self.center.handle(USER, "enable")
        with self.assertRaises(CenterError):
            await self.center.handle("../bad", "status")

    async def test_role_detail_marks_center_authorized_without_secret(self):
        service = SnailAdminPageService(self.plugin)
        self.assertFalse(service._build_role_item(self.users()[0], 1)["center_authorized"])
        await self.save()
        item = service._build_role_item(self.users()[0], 1)
        self.assertTrue(item["center_authorized"])
        self.assertNotIn(AUTH_FIELD, item)
        self.assertNotIn(SECRET, str(item))
        self.assertFalse(service._build_role_item(self.users()[2], 3)["center_authorized"])
        detail = service._build_user_detail(USER)
        self.assertEqual(
            [role["center_authorized"] for role in detail["items"]],
            [True, True, False],
        )
        self.assertNotIn(SECRET, json.dumps(detail, ensure_ascii=False))
        self.assertNotIn(AUTH_FIELD, json.dumps(detail, ensure_ascii=False))
        await self.center.handle(USER, "remove")
        self.assertFalse(service._build_role_item(self.users()[0], 1)["center_authorized"])

    async def test_portal_match_and_save_only_selected_role(self):
        matched = await self.center.match_roles(USER, "Bearer " + SECRET)
        self.assertEqual(
            {(item["game_id"], item["role_id"]) for item in matched},
            {("39", "demo"), ("26", "other")},
        )
        self.assertEqual(
            next(item for item in matched if item["game_id"] == "39")["role_name"],
            "演示",
        )
        self.assertEqual(
            next(item for item in matched if item["game_id"] == "26")["server_type"],
            "光子服",
        )
        saved = await self.center.save_for_role(USER, SECRET, "39", "demo")
        self.assertEqual(saved["role_id"], "demo")
        users = self.users()
        self.assertTrue(users[0][AUTH_FIELD])
        self.assertNotIn(AUTH_FIELD, users[1])
        self.assertNotIn(AUTH_FIELD, users[2])
        self.assertEqual(decrypt_data(users[0][AUTH_FIELD], KEY), SECRET)
        await self.center.save_for_role(USER, "Bearer another_valid_token", "26", "other")
        users = self.users()
        self.assertTrue(users[0][AUTH_FIELD])
        self.assertTrue(users[1][AUTH_FIELD])
        self.assertNotIn(AUTH_FIELD, users[2])
        self.assertEqual(decrypt_data(users[1][AUTH_FIELD], KEY), "another_valid_token")
        with self.assertRaises(CenterError):
            await self.center.save_for_role(USER, SECRET, "39", "missing")
        self.plugin._paused = True
        with self.assertRaises(CenterError):
            await self.center.save_for_role(USER, SECRET, "39", "demo")
        self.plugin._paused = False

    async def test_portal_authorize_all_matched_and_claim_once(self):
        self.client.show.side_effect = [
            self.available,
            self.claimed,
            self.available,
            self.claimed,
        ]
        results = await self.center.authorize_and_claim(USER, "Bearer " + SECRET)
        self.assertEqual(
            {(item["game_id"], item["role_id"]) for item in results},
            {("39", "demo"), ("26", "other")},
        )
        self.assertEqual(self.client.claim.await_count, 6)
        for item in results:
            self.assertIn("已领取 3 项", item["claim_message"])
        users = self.users()
        self.assertTrue(users[0][AUTH_FIELD])
        self.assertTrue(users[1][AUTH_FIELD])
        self.assertNotIn(AUTH_FIELD, users[2])
        self.assertEqual(decrypt_data(users[0][AUTH_FIELD], KEY), SECRET)
        self.assertEqual(decrypt_data(users[1][AUTH_FIELD], KEY), SECRET)
        self.assertNotIn(SECRET, str(results))

    async def test_portal_center_auth_poll_results(self):
        from astrbot_plugin_marvelous_snail.main import MarvelousSnailPlugin

        plugin = object.__new__(MarvelousSnailPlugin)
        plugin._get_portal_settings = Mock(return_value=("https://portal.invalid", "sync"))
        plugin.center_gifts = Mock()
        plugin.center_gifts.authorize_and_claim = AsyncMock(
            return_value=[
                {
                    "game_id": "39",
                    "role_id": "demo",
                    "role_name": "演示",
                    "server_id": "101",
                    "server_name": "演示区服",
                    "os": "android",
                    "server_type": "官服",
                    "claim_message": "已领取 3 项（签到赠礼、每日赠礼、分享有礼）",
                }
            ]
        )
        plugin._portal_request = AsyncMock(
            side_effect=[
                {
                    "items": [
                        {
                            "request_id": "r-match",
                            "lease_token": "lease-1",
                            "action": "authorize",
                            "qq": USER,
                            "authorization": SECRET,
                        },
                    ]
                },
                {"ok": True},
            ]
        )
        handled = await plugin.sync_center_auth_requests()
        self.assertEqual(handled, 1)
        calls = plugin._portal_request.await_args_list
        self.assertEqual(calls[0].args, ("GET", "center-auth/pending"))
        self.assertEqual(calls[1].args[1], "center-auth/result")
        self.assertEqual(calls[1].kwargs["json_body"]["status"], "saved")
        self.assertEqual(
            calls[1].kwargs["json_body"]["roles"][0]["role_id"], "demo"
        )
        self.assertIn(
            "已领取 3 项", calls[1].kwargs["json_body"]["roles"][0]["claim_message"]
        )
        plugin.center_gifts.authorize_and_claim.assert_awaited_once_with(USER, SECRET)
        self.assertNotIn(SECRET, str(calls[1].kwargs["json_body"]))

    async def test_claim_for_user_only_reads_role_and_claims_three(self):
        await self.save()
        user = self.users()[0]
        result = await self.center.claim_for_user(user)
        self.assertEqual(result["success_count"], 3)
        self.assertEqual(result["claimed_gifts"], [SIGN, DAILY, SHARE])
        self.assertEqual(self.client.claim.await_count, 3)
        self.assertEqual(
            self.client.claim.await_args_list[0].args[1].name, SIGN
        )
        self.assertEqual(
            self.client.claim.await_args_list[0].args[0]["role_id"], "demo"
        )
        self.client.show.side_effect = None
        self.client.show.return_value = self.claimed
        again = await self.center.claim_for_user(user)
        self.assertEqual(again["success_count"], 0)
        self.assertEqual(again["failed_count"], 0)
        self.assertEqual(self.client.claim.await_count, 3)

    async def test_claim_failures_and_mode_switch(self):
        self.assertIsNone(await self.center.claim_for_user(self.users()[0]))
        self.assertIsNone(await self.center.claim_for_user(self.users()[2]))
        await self.save()
        self.client.roles.reset_mock()
        user = self.users()[0]
        self.plugin._mode = "none"
        skipped = await self.center.claim_for_user(user)
        self.assertTrue(skipped["skipped"])
        self.client.roles.assert_not_called()
        self.plugin._mode = "all"

        self.client.roles.side_effect = LoginExpired("授权已失效")
        expired = await self.center.claim_for_user(user)
        self.assertIn("失效", expired["failed_reasons"][0])
        self.client.roles.side_effect = None

        self.client.roles.return_value = {
            ("39", "someone-else"): role_record("39", "someone-else")
        }
        mismatch = await self.center.claim_for_user(user)
        self.assertIn("不匹配", mismatch["failed_reasons"][0])

        broken = dict(user)
        broken[AUTH_FIELD] = "not-a-valid-token"
        invalid = await self.center.claim_for_user(broken)
        self.assertIn("无法解密", invalid["failed_reasons"][0])
        self.client.claim.assert_not_called()

    async def test_claim_partial_and_pending_stock(self):
        await self.save()
        user = self.users()[0]
        self.client.claim.side_effect = [True, False, CenterError("未确认")]
        self.client.show.side_effect = [self.available, self.available]
        result = await self.center.claim_for_user(user)
        self.assertEqual(result["success_count"], 1)
        self.assertEqual(result["failed_count"], 2)
        self.assertEqual(result["claimed_gifts"], [SIGN])
        self.assertIn(DAILY, result["failed_gifts"])
        self.assertIn("官网已受理，库存待确认", " ".join(result["messages"]))
        self.assertEqual(self.client.show.await_count, 2)

    async def test_merge_summaries(self):
        activity = {
            "success_count": 1,
            "failed_count": 0,
            "messages": ["活动礼包成功"],
            "claimed_gifts": ["活动A"],
            "failed_gifts": [],
            "failed_reasons": [],
            "has_claim_attempt": True,
            "skipped": False,
        }
        center = {
            "success_count": 2,
            "failed_count": 1,
            "messages": ["签到赠礼：领取成功"],
            "claimed_gifts": [SIGN, DAILY],
            "failed_gifts": [SHARE],
            "failed_reasons": ["分享有礼：未确认"],
            "has_claim_attempt": True,
            "skipped": False,
        }
        merged = MarvelousSnailPluginBase._merge_gift_summaries(activity, center)
        self.assertEqual(merged["success_count"], 3)
        self.assertEqual(merged["failed_count"], 1)
        self.assertEqual(merged["claimed_gifts"], ["活动A", SIGN, DAILY])
        self.assertEqual(merged["failed_gifts"], [SHARE])
        self.assertTrue(merged["has_claim_attempt"])
        self.assertIsNone(MarvelousSnailPluginBase._merge_gift_summaries(None))

    async def test_manual_sign_claims_center_after_sign(self):
        from astrbot_plugin_marvelous_snail.core import web_binding
        from astrbot_plugin_marvelous_snail.main import MarvelousSnailPlugin

        with tempfile.TemporaryDirectory() as folder:
            plugin = object.__new__(MarvelousSnailPlugin)
            plugin.data_dir = Path(folder)
            plugin.plugin_dir = Path(folder)
            plugin.config = {"encryption_secret_key": KEY, "headers": "{}"}
            plugin.headers = {"x-synthetic": "1"}
            plugin.center_gifts = service.CenterGifts(plugin)
            record = {
                "account": enc("13800000001"),
                "role_id": enc("demo"),
                "info": "官服演示",
                "game_id": "39",
                "sign_status": {
                    "state": "pending",
                    "message": "待签到",
                    "updated_at": 0,
                },
                AUTH_FIELD: enc(SECRET),
            }
            path = plugin._get_user_file(USER)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"users": [record], "num": 1}, ensure_ascii=False),
                encoding="utf-8",
            )
            users = plugin._load_user_data(USER)["users"]
            events = []

            async def fake_sign(*args, **kwargs):
                events.append("sign")
                return {"code": 200, "message": "签到成功"}

            async def fake_roles():
                events.append("center")
                return {("39", "demo"): role_record("39", "demo")}

            server_role = {
                "game_id": "39",
                "role_id": "demo",
                "role_name": "演示",
                "server_id": "101",
                "server_name": "演示区服",
                "platform": "android",
                "score": "1",
            }
            self.client.roles.side_effect = fake_roles
            self.client.show.side_effect = None
            self.client.show.return_value = self.available
            activity = {
                "success_count": 1,
                "failed_count": 0,
                "messages": ["活动成功"],
                "claimed_gifts": ["活动A"],
                "failed_gifts": [],
                "failed_reasons": [],
                "has_claim_attempt": True,
                "skipped": False,
            }
            with (
                patch.object(web_binding, "get_server", new=AsyncMock(return_value=[server_role])),
                patch.object(web_binding, "binds_account", new=AsyncMock(return_value={"code": 200})),
                patch.object(web_binding, "sign_request", new=AsyncMock(side_effect=fake_sign)),
                patch.object(plugin, "_claim_activity_gifts_for_role", new=AsyncMock(return_value=activity)),
            ):
                success, already, failed, details = await plugin._sign_current_user_records(
                    USER, users
                )
            self.assertEqual((success, already, failed), (1, 0, 0))
            self.assertEqual(events[-2:], ["sign", "center"])
            self.assertEqual(self.client.claim.await_count, 3)
            self.assertTrue(any("领取礼包成功" in item for item in details))
            saved = plugin._load_user_data(USER)["users"][0]
            self.assertEqual(saved["sign_status"]["state"], "success")
            self.assertTrue(saved[AUTH_FIELD])
            self.assertEqual(decrypt_data(saved[AUTH_FIELD], KEY), SECRET)

    async def test_admin_role_detail_sign_claims_center_and_returns_gift_message(self):
        from astrbot_plugin_marvelous_snail.core import admin_page
        from astrbot_plugin_marvelous_snail.main import MarvelousSnailPlugin

        with tempfile.TemporaryDirectory() as folder:
            plugin = object.__new__(MarvelousSnailPlugin)
            plugin.data_dir = plugin.plugin_dir = Path(folder)
            plugin.config = {"encryption_secret_key": KEY, "headers": "{}"}
            plugin.headers = {"x-synthetic": "1"}
            plugin.center_gifts = service.CenterGifts(plugin)
            plugin._mode = "all"
            plugin._paused = False
            plugin._manual_sign_locks = {}
            record = {
                "account": enc("13800000001"),
                "role_id": enc("demo"),
                "info": "官服演示",
                "game_id": "39",
                "sign_status": {
                    "state": "pending",
                    "message": "待签到",
                    "updated_at": 0,
                },
                AUTH_FIELD: enc(SECRET),
                AUTH_EXPIRES_FIELD: int(time.time()) + 86400,
            }
            path = plugin._get_user_file(USER)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"users": [record], "num": 1}, ensure_ascii=False),
                encoding="utf-8",
            )
            admin_service = SnailAdminPageService(plugin)
            server_role = {
                "game_id": "39",
                "role_id": "demo",
                "role_name": "演示",
                "server_id": "101",
                "server_name": "演示区服",
                "platform": "android",
                "score": "1",
            }
            self.client.roles.side_effect = None
            self.client.roles.return_value = {
                ("39", "demo"): role_record("39", "demo")
            }
            self.client.show.side_effect = None
            self.client.show.return_value = self.available
            self.client.claim.reset_mock()
            self.client.claim.return_value = True
            with (
                patch.object(
                    admin_page,
                    "get_server",
                    new=AsyncMock(return_value=[server_role]),
                ),
                patch.object(
                    admin_page,
                    "binds_account",
                    new=AsyncMock(return_value={"code": 200}),
                ),
                patch.object(
                    admin_page,
                    "sign_request",
                    new=AsyncMock(return_value={"code": 200, "message": "签到成功"}),
                ),
                patch.object(
                    plugin,
                    "_claim_activity_gifts_for_role",
                    new=AsyncMock(return_value=None),
                ),
            ):
                result = await admin_service.sign_binding(
                    {"qq": USER, "index": 1}
                )
            self.assertIn(result["state"], {"success", "already_claimed"})
            self.assertTrue(result["gift_claimed"])
            self.assertIn("礼包已领取 3 项", result["gift_message"])
            self.assertIn(SIGN, result["gift_message"])
            self.assertEqual(self.client.claim.await_count, 3)
            saved = plugin._load_user_data(USER)["users"][0]
            self.assertEqual(saved["sign_status"]["state"], "success")
            self.assertTrue(saved[AUTH_FIELD])

    async def test_no_independent_job_or_commands(self):
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from astrbot_plugin_marvelous_snail.main import MarvelousSnailPlugin

        plugin = object.__new__(MarvelousSnailPlugin)
        plugin.context = Mock()
        plugin.data_dir = plugin.cache_dir = plugin.plugin_dir = self.plugin.data_dir
        plugin.config = {"headers": "{}"}
        plugin.headers = {}
        plugin.scheduler = AsyncIOScheduler()
        plugin.configure_strategy_job = AsyncMock()
        plugin.center_gifts = self.center
        try:
            await plugin.initialize()
            self.assertIsNone(plugin.scheduler.get_job("center_gifts_job"))
            expiry_job = plugin.scheduler.get_job("center_gifts_expiry_job")
            self.assertIsNotNone(expiry_job)
            self.assertIn("minute='5'", str(expiry_job.trigger))
            self.assertFalse(hasattr(MarvelousSnailPlugin, "center_preview"))
            self.assertFalse(hasattr(MarvelousSnailPlugin, "center_claim"))
            self.assertFalse(hasattr(service.CenterGifts, "scheduled"))
        finally:
            plugin.scheduler.shutdown(wait=False)

    async def test_daily_sign_in_claims_center_after_sign(self):
        from astrbot_plugin_marvelous_snail.core import account_feature
        from astrbot_plugin_marvelous_snail.main import MarvelousSnailPlugin

        with tempfile.TemporaryDirectory() as folder:
            plugin = object.__new__(MarvelousSnailPlugin)
            plugin.data_dir = Path(folder)
            plugin.plugin_dir = Path(folder)
            plugin.config = {"encryption_secret_key": KEY, "headers": "{}"}
            plugin.headers = {"x-synthetic": "1"}
            plugin.center_gifts = service.CenterGifts(plugin)
            plugin._auto_sign_progress = {}
            plugin.randomizer = random.SystemRandom()
            plugin.scheduler = Mock()
            plugin.scheduler.get_job.return_value = None
            plugin._get_signin_notification_settings = Mock(
                return_value={"enabled": False}
            )
            record = {
                "account": enc("13800000001"),
                "role_id": enc("demo"),
                "info": "官服演示",
                "game_id": "39",
                "sign_status": {
                    "state": "pending",
                    "message": "待签到",
                    "updated_at": 0,
                },
                AUTH_FIELD: enc(SECRET),
            }
            path = plugin._get_user_file(USER)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"users": [record], "num": 1}, ensure_ascii=False),
                encoding="utf-8",
            )
            plugin._prepare_scheduled_user_files = Mock(
                return_value=([], [path])
            )
            events = []

            async def fake_sign(*args, **kwargs):
                events.append("sign")
                return {"code": 200, "message": "签到成功"}

            async def fake_roles():
                events.append("center")
                return {("39", "demo"): role_record("39", "demo")}

            self.client.roles.side_effect = fake_roles
            self.client.show.side_effect = None
            self.client.show.return_value = self.available
            server_role = {
                "game_id": "39",
                "role_id": "demo",
                "role_name": "演示",
                "server_id": "101",
                "server_name": "演示区服",
                "platform": "android",
                "score": "1",
            }
            with (
                patch.object(account_feature.asyncio, "sleep", new=AsyncMock()),
                patch.object(
                    account_feature,
                    "get_server",
                    new=AsyncMock(return_value=[server_role]),
                ),
                patch.object(
                    account_feature,
                    "binds_account",
                    new=AsyncMock(return_value={"code": 200}),
                ),
                patch.object(
                    account_feature,
                    "sign_request",
                    new=AsyncMock(side_effect=fake_sign),
                ),
                patch.object(
                    plugin,
                    "_claim_activity_gifts_for_role",
                    new=AsyncMock(
                        return_value={
                            "success_count": 0,
                            "failed_count": 0,
                            "messages": [],
                            "claimed_gifts": [],
                            "failed_gifts": [],
                            "failed_reasons": [],
                            "has_claim_attempt": False,
                            "skipped": False,
                        }
                    ),
                ),
            ):
                await plugin._auto_sign_in_once()
            self.assertEqual(events, ["sign", "center"])
            self.assertEqual(self.client.claim.await_count, 3)
            saved = plugin._load_user_data(USER)["users"][0]
            self.assertEqual(saved["sign_status"]["state"], "success")
            self.assertEqual(decrypt_data(saved[AUTH_FIELD], KEY), SECRET)

    async def test_route(self):
        context = Mock()
        controller = SnailAdminPageController(context, self.plugin)
        controller.register_routes()
        routes = {c.args[0]: c.args[1] for c in context.register_web_api.call_args_list}
        self.assertTrue(all(callable(h) for h in routes.values()))
        self.assertIn("/astrbot_plugin_marvelous_snail/admin/signin/center", routes)
        with (
            patch.object(controller, "_json_body", new_callable=AsyncMock) as body,
            patch.object(controller, "_jsonify", side_effect=lambda x: x),
        ):
            body.return_value = {"action": "save", "qq": USER, "token": SECRET}
            result = await controller.page_center_gifts()
            self.assertEqual(result["data"]["roles"], 2)
            self.assertNotIn(SECRET, str(result))
            body.return_value["action"] = "enable"
            with self.assertRaises(ValueError):
                await controller.page_center_gifts()


if __name__ == "__main__":
    unittest.main()
