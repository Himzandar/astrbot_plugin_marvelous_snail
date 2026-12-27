"""充值中心免费赠礼：授权随角色绑定保存，随角色签到领取。"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timedelta, timezone

import aiohttp
from astrbot.api import logger

from .center_api import (
    GIFTS,
    SETTINGS,
    CenterClient,
    CenterError,
    Gift,
    LoginExpired,
)
from .utils import binding_lock

CHINA = timezone(timedelta(hours=8))
QQ = re.compile(r"[0-9]{5,12}")
AUTH_FIELD = "center_authorization"
AUTH_EXPIRES_FIELD = "center_authorization_expires_at"
AUTH_TTL_SECONDS = 27 * 24 * 60 * 60


def authorization_active(record, now_ts: int | None = None) -> bool:
    """判断角色授权是否仍在 27 天有效期内。旧记录缺少到期时间时暂时兼容。"""
    if not isinstance(record, dict):
        return False
    token = record.get(AUTH_FIELD)
    if not isinstance(token, str) or not token.strip():
        return False
    expires_at = record.get(AUTH_EXPIRES_FIELD)
    if expires_at is None:
        return True
    try:
        expires = int(expires_at)
    except (TypeError, ValueError):
        return False
    return expires > (int(time.time()) if now_ts is None else int(now_ts))


def now():
    return datetime.now(CHINA)


class CenterGifts:
    def __init__(self, plugin):
        self.plugin = plugin
        self.locks = {}

    def _bound_records(self, qq: str) -> dict[tuple[str, str], list[dict]]:
        """返回该 QQ 下官服/光子服角色记录，按游戏和角色 ID 分组。"""
        data = self.plugin._load_user_data(qq) or {}
        users = data.get("users", []) if isinstance(data, dict) else []
        bound: dict[tuple[str, str], list[dict]] = {}
        for user in users:
            if not isinstance(user, dict) or self.plugin._is_channel_record(user):
                continue
            identity = self.plugin._role_identity_from_user(user)
            if not identity or identity[1] not in SETTINGS or not identity[2]:
                continue
            bound.setdefault((identity[1], identity[2]), []).append(user)
        return bound

    def _status(self, qq: str, message: str = "") -> dict:
        count = sum(
            authorization_active(user)
            for records in self._bound_records(qq).values()
            for user in records
        )
        if message:
            return {"roles": count, "message": message}
        detail = (
            f"已为 {count} 个已绑定角色保存充值中心授权"
            if count
            else "尚未保存充值中心授权"
        )
        return {"roles": count, "message": detail}

    async def handle(self, qq, action, token=""):
        if not isinstance(qq, str) or not QQ.fullmatch(qq):
            raise CenterError("请输入有效的 QQ 号")
        if action not in ("status", "save", "remove"):
            raise CenterError("未知赠礼操作")
        lock = self.locks.setdefault(qq, asyncio.Lock())
        if lock.locked():
            raise CenterError("授权操作进行中，请稍后再试")
        try:
            async with lock:
                return await self._handle(qq, action, token)
        except CenterError:
            raise
        except Exception:
            logger.warning("充值中心授权处理异常，已停止本次操作")
            raise CenterError("充值中心授权处理异常，请核对官网和本地配置") from None

    async def _handle(self, qq, action, token):
        if action == "status":
            return self._status(qq)
        if self._is_signing():
            raise CenterError("签到任务正在执行，请稍后再修改授权")
        if action == "remove":
            removed = 0
            with binding_lock:
                data = self.plugin._load_user_data(qq)
                users = data.get("users", []) if isinstance(data, dict) else []
                for user in users:
                    if isinstance(user, dict) and (
                        AUTH_FIELD in user or AUTH_EXPIRES_FIELD in user
                    ):
                        user.pop(AUTH_FIELD, None)
                        user.pop(AUTH_EXPIRES_FIELD, None)
                        removed += 1
                if removed and not self.plugin._save_user_data(qq, data):
                    raise CenterError("授权清除保存失败，请稍后重试")
            return self._status(
                qq,
                "已清除充值中心授权，签到绑定保留" if removed else "尚未保存充值中心授权",
            )

        token = self._normalize_token(token)
        roles = await self._fetch_roles(token)
        encrypted = self.plugin._encrypt_data(token)
        expires_at = int(now().timestamp()) + AUTH_TTL_SECONDS
        matched = 0
        with binding_lock:
            data = self.plugin._load_user_data(qq)
            if not isinstance(data, dict):
                data = {"users": []}
            users = data.get("users", [])
            if not isinstance(users, list):
                users = []
            targets = []
            for user in users:
                if not isinstance(user, dict) or self.plugin._is_channel_record(user):
                    continue
                identity = self.plugin._role_identity_from_user(user)
                if not identity or identity[1] not in SETTINGS or not identity[2]:
                    continue
                if (identity[1], identity[2]) in roles:
                    targets.append(user)
            if not targets:
                raise CenterError("该授权与本地绑定无匹配角色，仅支持官服和光子服")
            for user in targets:
                user[AUTH_FIELD] = encrypted
                user[AUTH_EXPIRES_FIELD] = expires_at
                matched += 1
            if not self.plugin._save_user_data(qq, data):
                raise CenterError("授权保存失败，请检查绑定数据权限")
        return self._status(
            qq,
            f"已验证并保存 {matched} 个角色的授权，签到后将自动领取赠礼",
        )

    @staticmethod
    def _normalize_token(token) -> str:
        if not isinstance(token, str):
            raise CenterError("授权格式无效")
        token = re.sub(r"^Bearer\s+", "", token.strip(), flags=re.IGNORECASE)
        if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,4096}", token):
            raise CenterError("请填写充值中心的登录令牌")
        return token

    @staticmethod
    async def _fetch_roles(token: str) -> dict:
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar()
        ) as session:
            return await CenterClient(session, token).roles()

    async def match_roles(self, qq, token) -> list[dict]:
        """验证令牌并返回该 QQ 已绑定且令牌可用的角色。"""
        if not isinstance(qq, str) or not QQ.fullmatch(qq):
            raise CenterError("请输入有效的 QQ 号")
        token = self._normalize_token(token)
        roles = await self._fetch_roles(token)
        bound = self._bound_records(qq)
        result: list[dict] = []
        for (game_id, role_id) in bound:
            role = roles.get((game_id, role_id))
            if not role:
                continue
            result.append(
                {
                    "game_id": game_id,
                    "role_id": role_id,
                    "role_name": str(role.get("role_name", "")),
                    "server_id": str(role.get("server_id", "")),
                    "server_name": str(role.get("server_name", "")),
                    "os": str(role.get("os", "")),
                    "server_type": "官服" if game_id == "39" else "光子服",
                }
            )
        return result

    async def save_for_role(self, qq, token, game_id, role_id) -> dict:
        """把网页提交的令牌只写入所选且已绑定的角色记录。"""
        if not isinstance(qq, str) or not QQ.fullmatch(qq):
            raise CenterError("请输入有效的 QQ 号")
        if self._is_signing():
            raise CenterError("签到任务正在执行，请稍后再保存授权")
        game = str(game_id or "").strip()
        rid = str(role_id or "").strip()
        if game not in SETTINGS or not rid:
            raise CenterError("请选择有效的最强蜗牛角色")
        token = self._normalize_token(token)
        roles = await self._fetch_roles(token)
        key = (game, rid)
        role = roles.get(key)
        if not role:
            raise CenterError("所选角色不在该令牌对应的账号下，请重新验证")
        encrypted = self.plugin._encrypt_data(token)
        expires_at = int(now().timestamp()) + AUTH_TTL_SECONDS
        matched = 0
        with binding_lock:
            data = self.plugin._load_user_data(qq)
            if not isinstance(data, dict):
                data = {"users": []}
            users = data.get("users", [])
            if not isinstance(users, list):
                users = []
            for user in users:
                if not isinstance(user, dict) or self.plugin._is_channel_record(user):
                    continue
                identity = self.plugin._role_identity_from_user(user)
                if not identity or identity[1] not in SETTINGS:
                    continue
                if (identity[1], identity[2]) != key:
                    continue
                user[AUTH_FIELD] = encrypted
                user[AUTH_EXPIRES_FIELD] = expires_at
                matched += 1
            if not matched:
                raise CenterError("所选角色尚未绑定到该 QQ，请先完成签到绑定")
            if not self.plugin._save_user_data(qq, data):
                raise CenterError("授权保存失败，请稍后重试")
        return {
            "game_id": game,
            "role_id": rid,
            "role_name": str(role.get("role_name", "")),
            "message": "授权已保存，该角色下次签到后将自动领取免费赠礼",
        }

    @staticmethod
    def describe_claim_summary(summary: dict | None) -> str:
        if not isinstance(summary, dict):
            return "本次未执行领取"
        if summary.get("skipped"):
            return str(summary.get("skip_reason", "") or "本次未执行领取")
        success = int(summary.get("success_count", 0) or 0)
        failed = int(summary.get("failed_count", 0) or 0)
        parts: list[str] = []
        if success:
            names = "、".join(
                str(name) for name in summary.get("claimed_gifts", []) if str(name)
            )
            parts.append(f"已领取 {success} 项" + (f"（{names}）" if names else ""))
        if failed:
            reasons = "；".join(
                str(reason)
                for reason in summary.get("failed_reasons", [])
                if str(reason)
            )
            parts.append(f"失败 {failed} 项" + (f"（{reasons}）" if reasons else ""))
        return "；".join(parts) if parts else "暂无可领取赠礼"

    async def authorize_and_claim(self, qq, token) -> list[dict]:
        """验证后授权该 QQ 下所有匹配角色，并逐个立即执行一次充值中心赠礼领取。"""
        if not isinstance(qq, str) or not QQ.fullmatch(qq):
            raise CenterError("请输入有效的 QQ 号")
        if self._is_signing():
            raise CenterError("签到任务正在执行，请稍后再保存授权")
        token = self._normalize_token(token)
        roles = await self._fetch_roles(token)
        encrypted = self.plugin._encrypt_data(token)
        expires_at = int(now().timestamp()) + AUTH_TTL_SECONDS
        targets: list[dict] = []
        keys: list[tuple[str, str]] = []
        seen: set[int] = set()
        with binding_lock:
            data = self.plugin._load_user_data(qq)
            if not isinstance(data, dict):
                data = {"users": []}
            users = data.get("users", [])
            if not isinstance(users, list):
                users = []
            for user in users:
                if not isinstance(user, dict) or self.plugin._is_channel_record(user):
                    continue
                identity = self.plugin._role_identity_from_user(user)
                if not identity or identity[1] not in SETTINGS:
                    continue
                key = (identity[1], identity[2])
                if key not in roles:
                    continue
                user[AUTH_FIELD] = encrypted
                user[AUTH_EXPIRES_FIELD] = expires_at
                if id(user) not in seen:
                    seen.add(id(user))
                    targets.append(user)
                    keys.append(key)
            if not targets:
                raise CenterError("未找到该 QQ 已绑定且令牌可用的官服或光子服角色")
            if not self.plugin._save_user_data(qq, data):
                raise CenterError("授权保存失败，请稍后重试")
        results: list[dict] = []
        for user, key in zip(targets, keys):
            role = roles[key]
            summary = await self.claim_for_user(user)
            results.append(
                {
                    "game_id": key[0],
                    "role_id": key[1],
                    "role_name": str(role.get("role_name", "")),
                    "server_id": str(role.get("server_id", "")),
                    "server_name": str(role.get("server_name", "")),
                    "os": str(role.get("os", "")),
                    "server_type": "官服" if key[0] == "39" else "光子服",
                    "claim_message": self.describe_claim_summary(summary),
                }
            )
        return results

    def _is_signing(self) -> bool:
        check = getattr(self.plugin, "_binding_pause_message", None)
        if callable(check) and check():
            return True
        locks = getattr(self.plugin, "_manual_sign_locks", {}) or {}
        if isinstance(locks, dict):
            for lock in locks.values():
                try:
                    if lock.locked():
                        return True
                except Exception:
                    continue
        return False

    async def cleanup_expired(self) -> dict[str, int]:
        """启动及每小时清理到期授权；旧记录补记 27 天到期时间。"""
        if self._is_signing():
            return {"removed": 0, "extended": 0, "files": 0, "skipped": 1}
        now_ts = int(now().timestamp())
        removed = 0
        extended = 0
        files = 0
        folder = self.plugin._get_user_dir()
        if not getattr(folder, "exists", lambda: False)():
            return {"removed": 0, "extended": 0, "files": 0, "skipped": 0}
        with binding_lock:
            for path in sorted(folder.glob("*.json")):
                qq = path.stem
                if not QQ.fullmatch(qq):
                    continue
                data = self.plugin._load_user_data(qq)
                if not isinstance(data, dict):
                    continue
                users = data.get("users", [])
                if not isinstance(users, list):
                    continue
                changed = False
                file_removed = 0
                file_extended = 0
                for user in users:
                    if not isinstance(user, dict) or self.plugin._is_channel_record(user):
                        continue
                    token = user.get(AUTH_FIELD)
                    if not isinstance(token, str) or not token.strip():
                        if AUTH_EXPIRES_FIELD in user:
                            user.pop(AUTH_EXPIRES_FIELD, None)
                            changed = True
                        continue
                    expires_raw = user.get(AUTH_EXPIRES_FIELD)
                    try:
                        expires_at = int(expires_raw) if expires_raw is not None else None
                    except (TypeError, ValueError):
                        expires_at = 0
                    if expires_at is None:
                        user[AUTH_EXPIRES_FIELD] = now_ts + AUTH_TTL_SECONDS
                        changed = True
                        file_extended += 1
                    elif expires_at <= now_ts:
                        user.pop(AUTH_FIELD, None)
                        user.pop(AUTH_EXPIRES_FIELD, None)
                        changed = True
                        file_removed += 1
                if changed and self.plugin._save_user_data(qq, data):
                    files += 1
                    removed += file_removed
                    extended += file_extended
        return {
            "removed": removed,
            "extended": extended,
            "files": files,
            "skipped": 0,
        }

    async def claim_for_user(self, user) -> dict | None:
        """在原签到之后，按该角色记录中的授权领取充值中心免费赠礼。"""
        if not isinstance(user, dict) or self.plugin._is_channel_record(user):
            return None
        encrypted = user.get(AUTH_FIELD)
        if not encrypted:
            return None
        if not authorization_active(user):
            return None
        if self.plugin._get_signin_gift_mode() == "none":
            return self._skipped()
        if not isinstance(encrypted, str):
            return self._failed("充值中心授权数据异常，请重新保存")
        try:
            token = self.plugin._decrypt_data(encrypted)
        except Exception:
            return self._failed("充值中心授权无法解密，请重新保存")
        identity = self.plugin._role_identity_from_user(user)
        if not identity or identity[1] not in SETTINGS:
            return self._failed("当前角色不支持充值中心赠礼")
        key = (identity[1], identity[2])
        try:
            async with aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar()
            ) as session:
                client = CenterClient(session, token)
                try:
                    roles = await client.roles()
                except LoginExpired:
                    return self._failed("充值中心授权已失效，请重新保存")
                except CenterError as exc:
                    return self._failed(str(exc))
                role = roles.get(key)
                if not role:
                    return self._failed("充值中心授权与当前角色不匹配，请重新保存")
                try:
                    gifts = await client.show(role)
                except LoginExpired:
                    return self._failed("充值中心授权已失效，请重新保存")
                except CenterError as exc:
                    return self._failed(str(exc))
                outcomes: dict[str, str] = {}
                for name in GIFTS:
                    if name not in gifts:
                        continue
                    try:
                        outcomes[name] = await self._one(client, role, gifts[name])
                    except LoginExpired:
                        return self._failed("充值中心授权已失效，请重新保存")
                    except CenterError as exc:
                        outcomes[name] = str(exc)
                if "领取成功" in outcomes.values():
                    await self._confirm(client, role, gifts, outcomes)
                return self._summarize(outcomes)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("充值中心赠礼处理异常，已停止本次领取")
            return self._failed("充值中心赠礼领取异常")

    @staticmethod
    def _skipped() -> dict:
        return {
            "success_count": 0,
            "failed_count": 0,
            "messages": ["礼包自动领取已关闭"],
            "claimed_gifts": [],
            "failed_gifts": [],
            "failed_reasons": [],
            "has_claim_attempt": False,
            "skipped": True,
            "skip_reason": "礼包自动领取已关闭",
        }

    @staticmethod
    def _failed(reason: str) -> dict:
        return {
            "success_count": 0,
            "failed_count": 1,
            "messages": [reason],
            "claimed_gifts": [],
            "failed_gifts": ["充值中心赠礼"],
            "failed_reasons": [reason],
            "has_claim_attempt": True,
            "skipped": False,
        }

    @staticmethod
    async def _one(client, role, gift: Gift) -> str:
        if not gift.available:
            return "已领或无库存"
        accepted = await client.claim(role, gift)
        return "领取成功" if accepted else "官网未受理，请核对"

    @staticmethod
    async def _confirm(client, role, gifts, outcomes):
        """仅复查库存；官网已受理时即使复查延迟也不再重复提交。"""
        try:
            fresh = await client.show(role)
        except CenterError:
            fresh = {}
        for name, outcome in outcomes.items():
            if outcome != "领取成功":
                continue
            item = fresh.get(name)
            if (
                not item
                or item.product != gifts[name].product
                or item.available
            ):
                outcomes[name] = "官网已受理，库存待确认"

    @staticmethod
    def _summarize(outcomes: dict[str, str]) -> dict:
        summary = {
            "success_count": 0,
            "failed_count": 0,
            "messages": [],
            "claimed_gifts": [],
            "failed_gifts": [],
            "failed_reasons": [],
            "has_claim_attempt": False,
            "skipped": False,
        }
        for name, outcome in outcomes.items():
            summary["messages"].append(f"{name}：{outcome}")
            if outcome in ("领取成功", "官网已受理，库存待确认"):
                summary["success_count"] += 1
                summary["claimed_gifts"].append(name)
                summary["has_claim_attempt"] = True
            elif outcome == "已领或无库存":
                continue
            else:
                summary["failed_count"] += 1
                summary["failed_gifts"].append(name)
                summary["failed_reasons"].append(outcome)
                summary["has_claim_attempt"] = True
        if not outcomes:
            summary["messages"].append("暂无开放的充值中心免费赠礼")
        return summary
