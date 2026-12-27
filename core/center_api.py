"""青瓷充值中心。只访问角色、活动与两个免费领取入口。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from uuid import uuid4

import aiohttp

CENTER = "https://pay.qingcigame.com/v1/pay/official"
ROLES = "https://sdk.qcplay.com/v5/game-role-info"
SETTINGS = {"39": "2", "26": "1"}
SIGN, DAILY, SHARE = "签到赠礼", "每日赠礼", "分享有礼"
GIFTS = (SIGN, DAILY, SHARE)


class CenterError(Exception):
    """只携带可安全展示的固定消息。"""


class LoginExpired(CenterError):
    pass


@dataclass(frozen=True)
class Gift:
    name: str
    available: bool
    product: str = ""


def _text(value) -> str:
    if type(value) not in (str, int):
        return ""
    return str(value).strip()


def _rows(value):
    return (
        [row for row in value if isinstance(row, dict)]
        if isinstance(value, list)
        else []
    )


def _name(product):
    key = _text(product.get("name"))
    if key in (SIGN, DAILY):
        return key
    config = product
    for part in ("i18n", "zh-cn", "config"):
        config = config.get(part)
        if not isinstance(config, dict):
            return ""
    return _text(config.get(key))


def _free(product):
    return (
        all(
            re.fullmatch(r"0(?:\.0+)?", _text(product.get(k)))
            for k in ("price", "points", "total_price", "exchange_level")
        )
        and _text(product.get("quantity")) == "1"
        and _text(product.get("type")) == "3"
        and re.fullmatch(r"[1-9][0-9]*", _text(product.get("id")))
    )


def parse_show(payload: dict, game: str) -> dict[str, Gift]:
    """按游戏匹配当前活动。缺字段、重复名称或价格不明确时跳过。"""
    rows = [
        o
        for o in _rows(payload.get("list"))
        if _text(o.get("game_id")) == game and _text(o.get("id")) == SETTINGS[game]
    ]
    if len(rows) != 1:
        raise CenterError("官网活动数据不匹配")
    page = rows[0]
    if _text(page.get("status")) != "1":
        return {}
    products = [
        p
        for group in _rows(page.get("category_related_list"))
        for p in _rows(group.get("game_pay_official_prop"))
    ]
    gifts = {}
    for name, limit in ((SIGN, "5"), (DAILY, "1")):
        matches = [p for p in products if _name(p) == name]
        if len(matches) != 1:
            continue
        p = matches[0]
        if not _free(p) or _text(p.get("limit_type")) != limit:
            continue
        product = _text(p["id"])
        if sum(_text(other.get("id")) == product for other in products) != 1:
            continue
        stock = (_text(p.get("game_stock")), _text(p.get("stock")))
        if all(s in ("0", "1") for s in stock):
            gifts[name] = Gift(name, stock == ("1", "1"), product)
    # 官网悬浮按钮先请求领取，再展示分享图。这里不复制或转发分享文案。
    if (
        _text(page.get("suspension_status")) == "1"
        and _text(page.get("suspension_quantity")) == "1"
        and _text(page.get("suspension_stock")) in ("0", "1")
        and _text(page.get("suspension_fb_is_share")) == "2"
        and _text(page.get("suspension_button_img"))
        and _text(page.get("suspension_link"))
    ):
        gifts[SHARE] = Gift(SHARE, _text(page["suspension_stock"]) == "0")
    return gifts


class CenterClient:
    def __init__(self, session: aiohttp.ClientSession, token: str):
        self.session = session
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept-Language": "zh-cn",
            "X-Game-Package": "com.qcplay.h5",
        }

    async def _request(self, method, url, *, headers=None, **kwargs):
        try:
            async with self.session.request(
                method,
                url,
                headers={**self.headers, **(headers or {})},
                timeout=aiohttp.ClientTimeout(total=12),
                allow_redirects=False,
                **kwargs,
            ) as response:
                if response.status == 401:
                    raise LoginExpired("充值中心授权已失效，请更新授权")
                if response.status != 200:
                    raise CenterError("官网请求异常，结果未确认")
                payload = await response.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError):
            raise CenterError("官网响应异常，结果未确认") from None
        if not isinstance(payload, dict):
            raise CenterError("官网响应异常，结果未确认")
        code = _text(payload.get("code"))
        if code == "401":
            raise LoginExpired("充值中心授权已失效，请更新授权")
        if code != "200":
            if method == "POST" and code == "409":
                return False
            raise CenterError("官网未确认，请在充值中心核对")
        if method == "POST":
            return True
        data = payload.get("metadata")
        if not isinstance(data, dict):
            raise CenterError("官网返回格式异常")
        return data

    async def roles(self) -> dict[tuple[str, str], dict]:
        data = await self._request(
            "GET",
            ROLES,
            params=[
                ("is_last_login", "1"),
                ("is_last_recharge", "1"),
                ("parent_game_id", "0"),
                ("game_id[]", "39"),
                ("game_id[]", "26"),
            ],
            headers={
                "X-Game-Id": "39",
                "X-Device-Os": "h5",
                "X-Source": "h5",
                "X-Sdk-Type": "qcweb",
                "X-Sdk-Version": "1.6.0",
                "X-Lifecycle-Id": str(uuid4()),
                "Accept-Encrypt": "Origin",
            },
        )
        roles, ambiguous = {}, set()
        for group in _rows(data.get("data")):
            game = _text(group.get("game_id"))
            if game not in SETTINGS:
                continue
            for role in _rows(group.get("role_list")):
                rid = _text(role.get("role_id"))
                fields = {
                    "game_id": game,
                    "official_setting_id": SETTINGS[game],
                    "role_id": rid,
                    "os": _text(role.get("os")),
                    "role_name": _text(role.get("role_name") or role.get("nickname")),
                    "server_id": _text(role.get("dist_id") or role.get("server_id")),
                    "server_name": _text(
                        role.get("dist_name") or role.get("server_name")
                    ),
                }
                key = (game, rid)
                if key in roles:
                    ambiguous.add(key)
                if all(fields.values()):
                    roles[key] = fields
        return {key: role for key, role in roles.items() if key not in ambiguous}

    async def show(self, role):
        game = role["game_id"]
        data = await self._request(
            "GET",
            f"{CENTER}/show/{game}",
            params={
                "role_id": role["role_id"],
                "server_id": role["server_id"],
                "officialSettingId": SETTINGS[game],
            },
        )
        return parse_show(data, game)

    async def claim(self, role, gift: Gift):
        if not gift.available:
            raise CenterError("无可领取库存")
        if gift.name == SHARE and not gift.product:
            return await self._request("POST", f"{CENTER}/suspension", data=role)
        if gift.name in (SIGN, DAILY) and gift.product:
            return await self._request(
                "POST", f"{CENTER}/pack", data={**role, "product_id": gift.product}
            )
        raise CenterError("跳过未知礼包")
