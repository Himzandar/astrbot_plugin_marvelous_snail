import asyncio
import json
import time
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.core.platform import MessageType as PlatformMessageType
from astrbot.core.utils.session_waiter import SessionController, session_waiter

from .code import extract_public_code, is_valid_public_code
from .public_strategy import PublicStrategyMixin, SOURCE_KEY
from .public_wechat import PublicPageError, parse_target
from .strategy_settings import is_strategy_service_enabled
from .utils import atomic_write_json

if TYPE_CHECKING:
    # 避免循环导入导致的类型检查问题，实际运行时 StrategyFeatureBase 会被正确替换为 MarvelousSnailPluginBase
    from .plugin_base import MarvelousSnailPluginBase as StrategyFeatureBase
else:
    # 在运行时，StrategyFeatureBase 将被定义为一个空类，避免导入错误
    class StrategyFeatureBase:
        pass


class StrategyFeatureMixin(PublicStrategyMixin, StrategyFeatureBase):
    """最强蜗牛攻略功能类，提供了与攻略相关的核心功能实现，包括获取最新文章、发送更新通知、搜索和选择攻略等。"""

    @staticmethod
    def _get_article_key(article: dict[str, Any]) -> str:
        """返回文章去重键，优先使用 aid，其次链接与标题。

        Args:
            article: 文章数据字典。
        Returns:
            str: 去重键；三个字段都缺失时返回空字符串。
        """
        for field in ("aid", "link", "title"):
            value = str(article.get(field, "") or "").strip()
            if value:
                return f"{field}:{value}"
        return ""

    def _is_strategy_service_enabled(self) -> bool:
        """读取攻略服务开关。

        读取失败时按“开启”处理，避免因为一个设置文件问题让功能整体不可用。

        Returns:
            bool: 攻略服务是否开启。
        """
        try:
            return is_strategy_service_enabled(self.data_dir)
        except (AttributeError, OSError, TypeError, ValueError) as exc:
            logger.warning(f"读取攻略服务开关失败，按开启处理: {exc}")
            return True

    def _strategy_paused_message(self) -> str:
        """返回攻略服务暂停时的统一提示。

        Returns:
            str: 面向用户的提示文案。
        """
        return "⏸ 攻略暂未开放，恢复时间未定。"

    async def _pause_if_strategy_disabled(self, event: AstrMessageEvent) -> bool:
        """攻略服务关闭时统一拦截攻略相关指令。

        Args:
            event: 消息事件对象。
        Returns:
            bool: 已拦截并回复时返回 True，否则返回 False。
        """
        if self._is_strategy_service_enabled():
            return False
        await event.send(event.plain_result(self._strategy_paused_message()))
        event.stop_event()
        return True

    async def _notify_strategy_article_update(
        self,
        name: str,
        article: dict[str, Any],
    ) -> bool:
        """当作者发布新文章时，发送更新通知给用户。

        Args:
            name: 作者名称。
            article: 文章信息字典，包含标题、简介和链接等。
        Returns:
            bool: 通知是否已成功推送到全部目标；失败时调用方不应把该文章记为已推送。
        """
        title = str(article.get("title", ""))
        digest = str(article.get("digest", ""))
        link = str(article.get("link", ""))
        data = self.read_file("push_datas", "strategy.json") or {}
        has_targets = bool(data.get("datas"))
        sent = not has_targets or await self._send_message(
            f"作者: {name}\n文章标题: {title}\n文章简介: {digest}\n链接: {link}"
        )
        if not sent:
            return False
        if name != "最强蜗牛":
            return sent

        code_info = await self.get_code(link)
        code = code_info.get("code")
        if not code:
            return sent

        send_txt = f"密令:{code}"
        if code_info.get("share") and digest:
            send_txt += f"\n{digest}"
            extra = digest.split("密令：", 1)[-1].strip()
            if "密令：" in digest and is_valid_public_code(extra):
                self.write_codes(extra)
        return not has_targets or await self._send_message(send_txt)

    async def del_saved_account_impl(self, event: AstrMessageEvent, name: str):
        if await self._deny_non_admin(event):
            return
        async with self._strategy_lock:
            authors = await self._guide_dict("authors")
            if name not in authors:
                yield event.plain_result("没有找到该已登记作者。")
                return
            sources = await self._guide_dict(SOURCE_KEY)
            if name in sources:
                sources.pop(name)
                await self.put_kv_data(SOURCE_KEY, sources)
            authors.pop(name)
            await self.put_kv_data("authors", authors)
        yield event.plain_result(f"已停止跟踪 {name}，保留历史缓存和推送去重记录。")

    async def _send_message(self, message: str) -> bool:
        """发送消息给已配置的推送用户。

        Args:
            message: 要发送的消息内容。
        Returns:
            bool: 至少有一个推送目标且全部发送成功时返回 True；未配置目标或有失败返回 False。
        """
        try:
            data = self.read_file("push_datas", "strategy.json")
            users = data.get("datas", []) if data else []
            if not isinstance(users, list) or not users:
                logger.warning("未配置推送用户，无法发送私聊消息")
                return False
            all_sent = True
            for user in users:
                message_chain = MessageChain().message(message)
                try:
                    await self.context.send_message(user, message_chain)  # type: ignore
                    logger.info(f"已发送消息给用户 {user}: {message}")
                except Exception as e:
                    all_sent = False
                    logger.error(f"发送消息给用户 {user} 失败: {e}")
            return all_sent
        except Exception as e:
            logger.error(f"发送消息失败: {e}")
            return False

    async def get_push_list_impl(self, event: AstrMessageEvent):
        """获取当前推送用户列表。
        Args:
            event: 消息事件对象。
        Returns:
            异步生成器，返回推送用户列表。
        """
        if await self._deny_non_admin(event):
            return
        data = self.read_file("push_datas", "strategy.json")
        if not data:
            yield event.plain_result("❌ 未配置推送用户")
            return
        push_list = data.get("datas", [])
        if not isinstance(push_list, list) or any(
            not isinstance(target, str) for target in push_list
        ):
            yield event.plain_result("❌ 推送配置格式异常，请联系管理员检查")
            return
        if push_list and event.get_message_type() != PlatformMessageType.FRIEND_MESSAGE:
            state = "已开启" if event.unified_msg_origin in push_list else "未开启"
            yield event.plain_result(
                f"已登记 {len(push_list)} 个攻略推送目标，当前会话{state}。"
                "完整目标标识可在管理员私聊或管理页查看。"
            )
            return
        if push_list:
            msg = "\n".join(push_list)
            yield event.plain_result(f"✅ 当前推送用户: {msg}")
        else:
            yield event.plain_result("❌ 没有开启自动推送的用户")

    async def push_zqwn_impl(self, event: AstrMessageEvent, enabled: str):
        """开启或关闭攻略推送功能。
        Args:
            event: 消息事件对象。
            enabled: "开启" 或 "关闭"。
        Returns:
            None
        """
        group_id = getattr(event.message_obj, "group_id", None)
        user_name = event.get_sender_name()
        uid = group_id
        if not group_id or group_id == 0:
            uid = user_name
        data = self.read_file("push_datas", "strategy.json")
        if not data:
            data = {"datas": []}
        push_targets = data.get("datas", [])
        if not isinstance(push_targets, list):
            yield event.plain_result("❌ 攻略推送配置格式异常，请联系管理员检查")
            return
        if enabled not in ["开启", "关闭"]:
            yield event.plain_result(
                "❌ 参数错误，请使用：最强蜗牛 攻略推送 开启 或 最强蜗牛 攻略推送 关闭"
            )
            return
        if enabled == "开启":
            if event.unified_msg_origin in push_targets:
                yield event.plain_result(f"✅ {uid} 已经开启自动推送，无需重复设置")
                return
            push_targets.append(event.unified_msg_origin)
            data["datas"] = push_targets
        else:
            if event.unified_msg_origin not in push_targets:
                yield event.plain_result(f"✅ {uid} 已经关闭自动推送，无需重复设置")
                return
            push_targets.remove(event.unified_msg_origin)
            data["datas"] = push_targets
        if not self.write_file("push_datas", "strategy.json", data):
            yield event.plain_result("❌ 保存攻略推送配置失败，请查看日志")
            return
        action = "开启" if enabled == "开启" else "关闭"
        yield event.plain_result(f"✅ {uid} 已{action}自动推送")

    async def save_strategy(self, author, data, *, synced_at=None, manual=False):
        """Atomically update the existing article cache. A corrupt cache is left for recovery."""
        file = self._get_author_cache_file(author)
        existing = {}
        if file.exists():
            existing = json.loads(file.read_text(encoding="utf-8"))
            if not isinstance(existing, dict) or not isinstance(existing.get("articles"), list):
                raise ValueError("原攻略缓存格式异常，已保留且未覆盖。")
        incoming = [data] if isinstance(data, dict) else data
        articles = self._merge_author_articles(existing.get("articles", []), incoming)
        payload = {**existing, "num": len(articles), "articles": articles}
        if manual:
            payload["manual_updated_at"] = int(time.time())
        else:
            payload["synced_at"] = synced_at if synced_at is not None else int(time.time())
        file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(file, payload)

    async def get_strategy_impl(self, event: AstrMessageEvent, parse_str: str):
        """获取攻略实现函数，支持用户选择作者和文章进行查询。
        Args:
            event: 消息事件对象。
            parse_str: 要解析的字符串。
        Returns:
            None
        """
        user_stage = "select_author"
        selected_author = None
        strategy_map: dict[int, tuple[str, str]] = {}
        plugin_data_path = self._get_author_cache_dir()
        if not plugin_data_path.exists():
            logger.info("攻略缓存目录不存在，当前没有可查询数据")
            await event.send(event.plain_result("❌ 暂无数据存储"))
            return
        json_files = list(plugin_data_path.glob("*.json"))
        authors = [file.stem for file in json_files]
        if not authors or len(authors) == 0:
            logger.info("没有已保存的作者和文章数据，请先添加作者并等待更新")
            await event.send(event.plain_result("❌ 暂无数据存储"))
            return
        await self._send_markdown_card(
            event,
            self._render_author_selection_markdown(authors),
        )
        group_id = getattr(event.message_obj, "group_id", None)
        user_id = None
        if group_id and group_id != 0:
            user_id = event.get_sender_id().replace("/", "_")

        @session_waiter(timeout=60)
        async def articles_waiter(
            controller: SessionController, event: AstrMessageEvent
        ):
            """等待用户选择文章的回调函数，处理用户输入并返回对应的攻略链接。
            Args:
                controller: 会话控制器对象。
                event: 消息事件对象。
            Returns:
                None
            """
            nonlocal user_stage, selected_author, strategy_map
            now_user_id = event.get_sender_id().replace("/", "_")
            if user_id and now_user_id != user_id:
                return
            arg = event.message_str.strip()
            parts = arg.split()
            if len(parts) == 0:
                logger.debug("攻略选择流程收到空输入，继续等待用户响应")
                return
            if self._is_exit_command(arg):
                await event.send(event.plain_result("✅ 已退出攻略查询流程"))
                controller.stop()
                return

            if user_stage == "select_author":
                index = 0
                if len(parts) == 1 and parts[0].isdigit():
                    index = int(parts[0])
                if index < 1 or index > len(authors):
                    return
                selected_author = authors[index - 1]
                result = await self.parse.parse_title_send_link(
                    plugin_data_path, selected_author, parse_str
                )
                if not result or not result.get("data"):
                    message = (
                        result.get("msg", f"❌ 作者 {selected_author} 没有文章数据")
                        if isinstance(result, dict)
                        else f"❌ 作者 {selected_author} 没有文章数据"
                    )
                    await event.send(
                        event.plain_result(
                            f"{message}\n请重新选择作者，或回复 退出 结束流程"
                        )
                    )
                    await self._send_markdown_card(
                        event,
                        self._render_author_selection_markdown(authors),
                    )
                    controller.keep(timeout=60, reset_timeout=True)
                    return
                user_stage = "select_article"
                results = result["data"]
                strategy_map = {
                    idx: (item.get("title", ""), item.get("link", ""))
                    for idx, item in enumerate(results, start=1)
                    if isinstance(item, dict)
                }
                await self._send_markdown_card(
                    event,
                    self._render_strategy_search_markdown(
                        selected_author,
                        parse_str,
                        results,
                    ),
                )
                controller.keep(timeout=60, reset_timeout=True)
            elif user_stage == "select_article":
                select_article_id = 0
                if len(parts) == 1 and parts[0].isdigit():
                    select_article_id = int(parts[0])
                else:
                    return
                if select_article_id < 1 or select_article_id > len(strategy_map):
                    return
                selected = strategy_map.get(select_article_id)
                if not selected:
                    return
                _title, link = selected
                await event.send(event.plain_result(link))
                controller.stop()
                return

        try:
            await articles_waiter(event)
        except TimeoutError:
            logger.warning("选择超时！")
            await event.send(event.plain_result("❌ 选择超时，终止运行"))
        except Exception as e:
            logger.error("选择发生错误" + str(e))
        event.stop_event()

    async def get_fugitives_impl(self, event: AstrMessageEvent, name: str):
        """获取特工逃犯信息实现函数，支持用户查询特工逃犯的奖励信息。
        Args:
            event: 消息事件对象。
            name: 逃犯名称。
        Returns:
            异步生成器，返回特工逃犯信息。
        """
        keyword = name.strip()
        if not keyword:
            yield event.plain_result(
                "❌ 请输入逃犯名称，例如：最强蜗牛 特工逃犯 白雪公主"
            )
            return

        data = self._load_fugitives_data()
        if not data:
            yield event.plain_result("❌ 逃犯数据不存在")
            return
        fugitives = data.get("fugitives", [])
        if not isinstance(fugitives, list):
            yield event.plain_result("❌ 逃犯数据格式错误")
            return

        exact_matches = [item for item in fugitives if item.get("name") == keyword]
        fuzzy_matches = [
            item
            for item in fugitives
            if isinstance(item, dict) and keyword in str(item.get("name", ""))
        ]
        matches = exact_matches or fuzzy_matches

        if not matches:
            fallback = data.get(
                "not_found_message",
                "未收录该逃犯，代表没有特殊奖励，可以直接打特工。",
            )
            yield event.plain_result(f"未收录逃犯“{keyword}”。{fallback}")
            return

        if not exact_matches and len(matches) > 1:
            names = "、".join(str(item.get("name", "未知")) for item in matches)
            yield event.plain_result(
                f"找到多个匹配项：{names}\n请提供更完整的逃犯名称。"
            )
            return

        yield event.plain_result(self._format_fugitive_result(matches[0]))

    async def get_code(self, link: str):
        try:
            target = parse_target(link)
            if target.kind != "article":
                return {"code": "", "share": False}
            html = await self._get_guide_client().article_html(target)
            code, share = await asyncio.to_thread(extract_public_code, html)
        except PublicPageError as exc:
            logger.info("公开文章密令未读取：%s", exc.code)
            return {"code": "", "share": False}
        if not code:
            self.write_code_error(target.url)
        for item in dict.fromkeys(code.splitlines()):
            self.write_codes(item)
        return {"code": code, "share": share}

    def write_codes(self, code: str):
        """将解析到的密令写入本地文件，保存最近两个月内的密令数据。
        Args:
            code: 解析到的密令。
        Returns:
            None
        """
        data = {"num": 0, "code": {}}
        codes_dir = self.data_dir / "codes"
        codes_dir.mkdir(parents=True, exist_ok=True)
        codes_file = codes_dir / "codes.json"
        codes = {}
        if codes_file.exists():
            try:
                with codes_file.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                    codes = data.get("code", {})
            except Exception as e:
                logger.error(f"读取原有密令数据失败: {e}")
        timestamp = int(time.time())
        month_str = time.strftime("%Y-%m", time.localtime(timestamp))
        codes[code] = month_str
        codes = self.delete_past_code(codes)
        data["code"] = codes
        data["num"] = len(codes)
        try:
            atomic_write_json(codes_file, data)
            logger.info(f"已将密令写入 {codes_file}")
        except Exception as e:
            logger.error(f"写入密令失败: {e}")

    def write_code_error(self, link: str):
        """将解析失败的密令链接写入本地文件。
        Args:
            link: 解析失败的密令链接。
        Returns:
            None
        """
        data = {"urls": []}
        codes_dir = self.data_dir / "codes"
        codes_dir.mkdir(parents=True, exist_ok=True)
        code_error_file = codes_dir / "code_error.json"
        urls = []
        if code_error_file.exists():
            try:
                with code_error_file.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                    urls = data.get("urls", [])
            except Exception as e:
                logger.error(f"读取原有解析失败链接数据失败: {e}")
        urls.append(link)
        data["urls"] = urls
        try:
            atomic_write_json(code_error_file, data)
            logger.info(f"已将解析失败的链接写入 {code_error_file}")
        except Exception as e:
            logger.error(f"写入解析失败链接失败: {e}")

    def delete_past_code(self, codes: dict):
        """删除过期的密令，只保留最近两个月内的密令。
        Args:
            codes: 当前的密令字典，格式为 {密令: 月份字符串}。
        Returns:
            dict: 过滤后的密令字典，只包含最近两个月内的密令。
        """
        current_timestamp = int(time.time())
        valid_codes = {}
        for code, month_str in codes.items():
            try:
                month_time = time.strptime(month_str, "%Y-%m")
                month_timestamp = int(time.mktime(month_time))
                if current_timestamp - month_timestamp <= 60 * 24 * 3600:
                    valid_codes[code] = month_str
                else:
                    logger.info(f"密令 {code} 已过期，删除")
            except Exception as e:
                logger.error(f"解析密令 {code} 的月份失败: {e}")
        return valid_codes

    async def send_code_impl(self, event: AstrMessageEvent) -> None:
        """发送密令实现函数，支持用户查询最新的密令信息并发送给用户。
        Args:
            event: 消息事件对象。
        Returns:
            None
        """
        if not self._is_strategy_service_enabled():
            await event.send(event.plain_result("⏸ 密令暂未开放，恢复时间未定。"))
            return
        await self._send_codes_to_event(event)
