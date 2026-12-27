# utils.py
import base64
import json
import os
import tempfile
import threading
import urllib.parse
from datetime import datetime
from copy import deepcopy
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any
from uuid import uuid4

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)


def atomic_write_json(
    path: str | Path,
    payload: Any,
    *,
    indent: int | None = 4,
    mode: int | None = None,
) -> None:
    """Write JSON through a unique temporary file and atomically replace the target.

    A direct ``open("w")`` truncates the original file before serialization finishes.
    That makes a process crash or a concurrent reader observe incomplete user data.
    The temporary file is created in the target directory so ``os.replace`` remains
    atomic on the same filesystem.

    Args:
        path: Destination JSON file.
        payload: JSON-serializable payload.
        indent: JSON indentation, or ``None`` for compact output.
        mode: Optional POSIX permissions for the final file.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    temp_path = Path(temp_name)
    descriptor_open = True
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
            descriptor_open = False
            json.dump(payload, handle, ensure_ascii=False, indent=indent)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            temp_path.chmod(mode)
        os.replace(temp_path, target)
    finally:
        if descriptor_open:
            os.close(file_descriptor)
        temp_path.unlink(missing_ok=True)


binding_lock = threading.RLock()


def read_binding_document(path: Path) -> dict[str, Any] | None:
    try:
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise RuntimeError("读取本地绑定数据失败") from exc
    if not isinstance(data, dict) or not isinstance(data.get("users", []), list):
        raise ValueError("本地绑定角色列表格式异常")
    return data


def binding_transaction(method):
    """Serialize synchronous binding read/modify/write operations."""
    @wraps(method)
    def locked(*args, **kwargs):
        with binding_lock:
            return method(*args, **kwargs)

    return locked


def find_binding_record(users, original, *, same_revision):
    """Find one binding incarnation, or an unchanged legacy record."""
    is_channel = (
        isinstance(original, dict)
        and str(original.get("binding_type", "")).strip().lower() == "channel"
    )
    required = ("platform", "role_id", "role_name") if is_channel else ("account", "role_id")
    if isinstance(original, dict) and all(
        isinstance(original.get(field), str) and original[field] for field in required
    ):
        # Compare stored tokens so a new encryption of the same role is a new binding.
        fields = ("account", "role_id", "app_id", "binding_type", "platform", "role_name")
        game_id = str(original.get("game_id", "39"))
        matches = [
            index for index, user in enumerate(users)
            if isinstance(user, dict)
            and str(user.get("game_id", "39")) == game_id
            and all(user.get(field) == original.get(field) for field in fields)
        ]
    elif same_revision:
        matches = [index for index, user in enumerate(users) if user == original]
    else:
        return None
    return matches[0] if len(matches) == 1 else None


def snapshot_sign_records(users, targets):
    return {
        id(user): deepcopy(user)
        for user in targets
        if isinstance(user, dict)
        and find_binding_record(users, user, same_revision=True) is not None
    }


@binding_transaction
def commit_sign_results(plugin, user_id, revision, results):
    """Apply only fields produced by this pass to matching live bindings."""
    data = read_binding_document(plugin._get_user_file(user_id))
    if data is None:
        return True
    users = data.get("users", [])
    if not isinstance(users, list):
        return False
    same_revision = revision is not None and plugin._user_file_revision(user_id) == revision
    changed = False
    for original, signed in results:
        index = find_binding_record(users, original, same_revision=same_revision)
        if index is None:
            continue
        target = users[index]
        if target.get("sign_status") != original.get("sign_status"):
            continue
        status = signed.get("sign_status")
        if not isinstance(status, dict):
            continue
        # Two equivalent outcomes can have the same second-resolution timestamp.
        previous = target.get("sign_status")
        target["sign_status"] = {
            **(previous if isinstance(previous, dict) else {}),
            **status,
            "_write_id": uuid4().hex,
        }
        for field in ("info", "game_id"):
            if field in signed and signed[field] != original.get(field) and (
                target.get(field) == original.get(field)
            ):
                target[field] = signed[field]
        changed = True
    return not changed or plugin._save_user_data(user_id, data)


def cron_to_human(cron: str) -> str:
    """将 5 段 cron（分 时 日 月 周）转换为中文易读描述
    Args:
        cron: 5 段 cron 表达式
    Returns:
        中文易读描述字符串
    """
    parts = cron.strip().split()
    if len(parts) != 5:
        raise ValueError("Cron 表达式必须是 5 段（分 时 日 月 周）")

    minute, hour, day, month, week = parts

    def parse_field(val, unit, names=None):
        """解析单个字段，支持 *, */n, 1, 1,2,3 和 1-5 等格式
        Args:
            val: 字段值
            unit: 单位
            names: 可选的名称映射字典
        Returns:
            解析后的字符串
        """
        if val == "*":
            return f"每{unit}"
        if val.startswith("*/"):
            return f"每{val[2:]}{unit}"
        if "," in val:
            items = val.split(",")
            return "、".join(
                names.get(i, f"{i}{unit}") if names else f"{i}{unit}" for i in items
            )
        if "-" in val:
            start, end = val.split("-")
            if names:
                return f"{names[start]}至{names[end]}"
            return f"{start}到{end}{unit}"
        return names.get(val, f"{val}{unit}") if names else f"{val}{unit}"

    week_names = {
        "0": "周日",
        "1": "周一",
        "2": "周二",
        "3": "周三",
        "4": "周四",
        "5": "周五",
        "6": "周六",
    }

    desc = []

    # 周
    if week != "*":
        desc.append(parse_field(week, "", week_names))

    # 月
    if month != "*":
        desc.append(parse_field(month, "月"))

    # 日
    if day != "*":
        desc.append(parse_field(day, "日"))
    elif week == "*":
        desc.append("每天")

    # 时间
    if hour == "*" and minute == "*":
        desc.append("每分钟")
    else:
        time_desc = []
        if hour != "*":
            time_desc.append(parse_field(hour, "点"))
        if minute != "*":
            time_desc.append(parse_field(minute, "分"))
        desc.append(" ".join(time_desc))

    return " ".join(desc)


async def send_msg(event: AstrMessageEvent, msg: str) -> int | None:
    """发送消息并返回消息ID
    Args:
        event: 消息事件对象
        msg: 要发送的消息内容
    Returns:
        发送平台如果不是 Aiocqhttp 则返回 None，如果是 Aiocqhttp 且发送失败则返回 None ，否则返回消息ID
    """
    try:
        if isinstance(event, AiocqhttpMessageEvent):
            payloads: dict = {"message": [{"type": "text", "data": {"text": msg}}]}
            if event.is_private_chat():
                payloads["user_id"] = event.get_sender_id()
                result = await event.bot.api.call_action("send_private_msg", **payloads)
            else:
                payloads["group_id"] = event.get_group_id()
                result = await event.bot.api.call_action("send_group_msg", **payloads)
            return result.get("message_id")

        await event.send(event.plain_result(msg))
        return None
    except Exception as exc:
        logger.error(f"发送消息失败: {exc}")
        return None


# ====================== AES 加密工具（个保法合规必备） ======================


@lru_cache(maxsize=8)
def _derive_fernet(secret_key: str) -> Fernet:
    """Derive and cache a Fernet instance for a normalized secret key."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"Himzandar",
        iterations=100000,
    )
    key = base64.urlsafe_b64encode(kdf.derive(secret_key.encode("utf-8")))
    return Fernet(key)


def get_fernet(secret_key: str) -> Fernet:
    """生成并缓存 Fernet 对象用于加密和解密。

    Args:
        secret_key: 配置中填写的加密密钥
    Returns:
        Fernet 对象
    """
    if not isinstance(secret_key, str) or not secret_key.strip():
        raise ValueError("未配置 encryption_secret_key，无法执行加解密")
    return _derive_fernet(secret_key.strip())


def encrypt_data(text: str, secret_key: str) -> str:
    """加密数据，返回加密后的字符串
    Args:
        text: 要加密的文本
        secret_key: 配置中填写的加密密钥
    Returns:
        加密后的字符串
    """
    return get_fernet(secret_key).encrypt(text.encode()).decode()


def decrypt_data(token: str, secret_key: str) -> str:
    """解密数据，返回解密后的字符串
    Args:
        token: 要解密的字符串
        secret_key: 配置中填写的加密密钥
    Returns:
        解密后的字符串
    """
    return get_fernet(secret_key).decrypt(token.encode()).decode()


def convert_to_query_bytes(data, account, page_id=1):
    """将输入字典转换为类似示例的 URL 查询字节串
    Args:
        data: 原始数据字典
        account: 外部传入的手机号（示例中固定为 "1234567890"）
        page_id: 固定页号，默认为 1
    Returns:
        bytes 类型的查询字符串
    """
    if not isinstance(data, dict):
        raise ValueError("角色数据格式无效")

    required_fields = [
        "game_id",
        "role_id",
        "role_name",
        "server_id",
        "server_name",
        "platform",
    ]
    missing_fields = [field for field in required_fields if not data.get(field)]
    if missing_fields:
        raise ValueError(f"角色数据缺少必要字段: {', '.join(missing_fields)}")

    # 构建基础参数
    params = {
        "account": account,
        "page_id": str(page_id),
        "game_id": str(data["game_id"]),
        "role_id": data["role_id"],
        "role_name": data["role_name"],
        "server_id": str(data["server_id"]),
        "server_name": data["server_name"],
        "type": data["platform"],  # 示例中 type 取自 platform
        "platform": data["platform"],
    }
    # 处理 extra 字段：转换为紧凑 JSON 字符串
    extra_raw = data.get("extra")
    extra_data = extra_raw.copy() if isinstance(extra_raw, dict) else {}
    # 将 score 统一转为字符串
    if "score" in extra_data:
        extra_data["score"] = str(extra_data["score"])

    # 紧凑 JSON，无空格
    params["extra"] = json.dumps(extra_data, separators=(",", ":"))

    # 进行 URL 编码（使用 quote 而非 quote_plus，保留空格为 %20）
    query_string = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return query_string.encode("utf-8")


def get_week():
    """获取当前星期几，返回 0-6 的整数，0 代表周一，6 代表周日
    Returns:
        int: 当前星期几，0-6 的整数
    """
    return datetime.now().weekday()
