"""Public strategy sources, per-album checkpoints, and guarded incremental delivery."""

import asyncio
import re
import time
import unicodedata
from contextlib import suppress

import aiohttp
from .public_wechat import BIZ, MESSAGES, PublicPageError, WeChatClient, parse_target

SOURCE_KEY = "public_strategy_sources"
SOURCE_LIMIT = 8
ROUND_SOURCE_LIMIT = 8
RECENT = 7 * 24 * 60 * 60
REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
SEEDS = {
    "北方方方方": (
        "https://mp.weixin.qq.com/mp/appmsgalbum?action=getalbum&__biz=MzAwMzAyMTQyOA%3D%3D&album_id=4588131234412232707",
        "https://mp.weixin.qq.com/mp/appmsgalbum?action=getalbum&__biz=MzAwMzAyMTQyOA%3D%3D&album_id=2467152609637089283",
    ),
    "贝塔的蜗牛日记": (
        "https://mp.weixin.qq.com/mp/appmsgalbum?action=getalbum&__biz=MzU4OTQ3Mjg5Ng%3D%3D&album_id=4322672759915413508",
    ),
}


def public_key(value):
    if isinstance(value, str):
        with suppress(PublicPageError):
            result = parse_target(value)
            if result.kind == "article":
                return result.key
    return ""


def same_owner(left, right):
    def clean(value):
        return "".join(unicodedata.normalize("NFKC", value or "").split())
    return bool(left and right and clean(left) == clean(right))


def check_owner(name, expected_biz, owner, actual_biz):
    if not owner or (not same_owner(name, owner) and not (actual_biz and actual_biz == expected_biz)):
        raise ValueError("网页显示的公众号与作者不匹配，未绑定或导入。")
    if re.fullmatch(BIZ, expected_biz or "") and actual_biz and actual_biz != expected_biz:
        raise ValueError("公众号标识与现有作者不符，未写入。")


def source_entries(name, registered_biz, saved):
    """Propose known seeds only for already-followed accounts, subject to live owner check."""
    saved = saved if isinstance(saved, dict) else {}
    albums = {url: state for url, state in saved.get("albums", {}).items() if isinstance(state, dict)}
    omitted = saved.get("omitted", [])
    for url in SEEDS.get(name, ()):
        target = parse_target(url)
        if url not in omitted and (not re.fullmatch(BIZ, str(registered_biz or "")) or registered_biz == target.biz):
            albums.setdefault(url, {"owner": name, "status": "unverified"})
    return albums


def article_dict(entry):
    record = {"title": entry.title or "微信公众号文章", "link": entry.target.url}
    if entry.published:
        record["create_time"] = entry.published
    if entry.message_id and entry.item_index:
        record["aid"] = f"{entry.message_id}_{entry.item_index}"
    return record


def next_update(previous, scan, *, now, automatic):
    """Onboard with a time barrier. Only a subsequent confirmed head scan may enqueue."""
    next_state = dict(previous)
    records = [article_dict(item) for item in scan.entries]
    head_records = [article_dict(item) for item in scan.head_entries]
    watermark = int(previous.get("watermark", 0) or 0)
    valid_times = [row.get("create_time", 0) for row in head_records if row.get("create_time", 0) <= now + 60]
    pending = {
        public_key(row.get("link")): row
        for row in previous.get("pending", [])
        if isinstance(row, dict) and isinstance(row.get("create_time"), int)
        and now - RECENT <= row["create_time"] <= now + 60 and public_key(row.get("link"))
    }
    if automatic and watermark and scan.connected:
        for row in head_records:
            stamp = row.get("create_time", 0)
            if max(watermark, now - RECENT) < stamp <= now + 60:
                pending[public_key(row["link"])] = row
    next_state.update(
        owner=scan.author or previous.get("owner", ""),
        title=scan.title or previous.get("title", ""),
        head=list(scan.head),
        cursor=list(scan.cursor) if scan.cursor else None,
        watermark=max(watermark or now, max(valid_times, default=0), now if not automatic else 0),
        pending=sorted(pending.values(), key=lambda row: row["create_time"])[-50:],
        status="ok" if scan.connected and scan.cursor is None else "partial",
        last_success=now,
    )
    return next_state, records


class PublicStrategyMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._strategy_lock = asyncio.Lock()
        self._guide_session = None
        self._guide_client = None

    def _get_guide_client(self):
        if self._guide_client is None:
            self._guide_session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=14, connect=5, sock_read=7),
                cookie_jar=aiohttp.DummyCookieJar(), trust_env=False, headers=REQUEST_HEADERS,
            )
            self._guide_client = WeChatClient(self._guide_session)
        return self._guide_client

    async def terminate(self):
        try:
            if self._guide_session is not None:
                await self._guide_session.close()
        finally:
            await super().terminate()

    async def _guide_dict(self, key):
        data = await self.get_kv_data(key, {})
        if not isinstance(data, dict):
            raise ValueError("攻略数据格式异常，已保留原记录。")
        return data

    async def public_strategy_status(self, authors):
        stored = await self._guide_dict(SOURCE_KEY)
        result = {}
        for name, biz in authors.items():
            albums = source_entries(name, biz, stored.get(name))
            result[name] = [{
                "url": url, "title": state.get("title", ""), "status": state.get("status", "unverified"),
                "last_success": state.get("last_success", 0),
            } for url, state in albums.items()]
        return result

    async def _guide_status_text(self, keyword=""):
        authors = await self._guide_dict("authors")
        status = await self.public_strategy_status(authors)
        cache = self._get_author_cache_dir()
        names = set(authors) | {p.stem for p in cache.glob("*.json")}
        if keyword:
            names = {name for name in names if keyword.casefold() in name.casefold()}
        lines = ["攻略服务已开启。" if self._is_strategy_service_enabled() else "攻略服务已暂停。"]
        for name in sorted(names)[:20]:
            albums = status.get(name, [])
            lines.append(f"{name}｜{'已登记' if name in authors else '仅本地缓存'}｜"
                         f"{len(albums)} 个已知合集" if albums else
                         f"{name}｜{'未覆盖，需补合集或单篇' if name in authors else '仅本地缓存'}")
            for item in albums[:SOURCE_LIMIT]:
                label = {"ok": "已成功读取", "partial": "部分读取，后续继续", "unverified": "迁移候选，尚未核验"}
                state = label.get(item["status"], MESSAGES.get(item["status"], "上次读取失败"))
                lines.append(f"  {item['title'] or '公开合集'}｜{state}\n  {item['url']}")
        lines.append("补来源：/最强蜗牛 作者添加 <公开合集或文章链接> [已有作者名]")
        return "\n".join(lines)

    async def _guide_bind(self, argument):
        link, _, alias = argument.strip().partition(" ")
        target = parse_target(link)
        alias = alias.strip()
        async with self._strategy_lock:
            authors = await self._guide_dict("authors")
            sources = await self._guide_dict(SOURCE_KEY)
            async with asyncio.timeout(45):
                client = self._get_guide_client()
                if target.kind == "article":
                    article = await client.article(target)
                    owner, biz = article.author, article.publisher_id
                    name = self._validate_data_name(alias or owner, "作者名称")
                    check_owner(name, str(authors.get(name, "")), owner, biz)
                    digest = " ".join(part.value for part in article.parts if part.kind == "text")[:320]
                    record = {"title": article.title, "link": article.target.url, "digest": digest}
                    if article.published:
                        record["create_time"] = article.published
                    if article.target.biz:
                        record["aid"] = article.target.number.replace(":", "_")
                    await self.save_strategy(name, record, synced_at=None, manual=True)
                    if name not in authors or (biz and not authors[name]):
                        await self.put_kv_data("authors", {**authors, name: biz})
                    lines = [f"已补录 {name} 的单篇攻略，未推送。"]
                    lines.extend(f"发现候选合集，可用作者添加验证：{a.url}" for a in article.albums[:3])
                    return "\n".join(lines)
                scan = await client.scan_album(target)
            owner = scan.author
            name = self._validate_data_name(alias or owner, "作者名称")
            check_owner(name, str(authors.get(name, "")), owner, target.biz)
            slot = dict(sources.get(name, {}))
            albums = source_entries(name, authors.get(name, ""), slot)
            if target.url not in albums and len(albums) >= SOURCE_LIMIT:
                raise ValueError(f"每位作者最多登记 {SOURCE_LIMIT} 个公开合集。")
            now = int(time.time())
            state, records = next_update(albums.get(target.url, {}), scan, now=now, automatic=False)
            await self.save_strategy(name, records, synced_at=now)
            albums[target.url] = state
            slot["albums"] = albums
            slot["omitted"] = [url for url in slot.get("omitted", []) if url != target.url]
            if not authors.get(name):
                await self.put_kv_data("authors", {**authors, name: target.biz})
            await self.put_kv_data(SOURCE_KEY, {**sources, name: slot})
            detail = "（有后续页，下次继续）" if scan.cursor else ""
            return f"已绑定 {name} 的公开合集，本轮读到 {len(records)} 条{detail}，未推送。"

    async def _guide_remove(self, argument):
        name, separator, url = argument.strip().rpartition(" ")
        if not separator:
            raise ValueError("用法：/最强蜗牛 攻略解绑 <作者名> <合集链接>")
        target = parse_target(url)
        async with self._strategy_lock:
            authors = await self._guide_dict("authors")
            sources = await self._guide_dict(SOURCE_KEY)
            if name not in authors:
                raise ValueError("没有该作者登记。")
            slot = dict(sources.get(name, {}))
            albums = source_entries(name, authors[name], slot)
            if target.url not in albums:
                raise ValueError("该作者未绑定此合集。")
            del albums[target.url]
            slot["albums"] = albums
            slot["omitted"] = sorted(set(slot.get("omitted", [])) | {target.url})
            await self.put_kv_data(SOURCE_KEY, {**sources, name: slot})
        return "已停止跟踪该合集，保留作者和本地攻略缓存。"

    async def _sync_public_strategies(self, name="", *, automatic=False):
        if not self._is_strategy_service_enabled():
            return ["攻略服务已暂停，未请求公开网页。"]
        if self._strategy_lock.locked():
            return ["已有攻略操作在进行，请稍后再试。"]
        async with self._strategy_lock:
            if not self._is_strategy_service_enabled():
                return ["攻略服务已暂停，未请求公开网页。"]
            authors = await self._guide_dict("authors")
            sources = await self._guide_dict(SOURCE_KEY)
            if name and name not in authors:
                return ["没有找到该已登记作者，请通过公开链接添加。"]
            messages = []
            # Give sources that have gone longest without an attempt priority.
            work = {
                (author, url): state.get("last_attempt", 0)
                for author, biz in authors.items() if not name or name == author
                for url, state in source_entries(author, biz, sources.get(author)).items()
            }
            selected = set(sorted(work, key=lambda pair: (work[pair], pair))[:ROUND_SOURCE_LIMIT])
            for author, biz in authors.items():
                if name and name != author:
                    continue
                slot = dict(sources.get(author, {}))
                albums = source_entries(author, biz, slot)
                if not albums:
                    messages.append(f"{author}：未覆盖，保留原缓存，请补公开合集或单篇链接。")
                    continue
                for url, previous in albums.items():
                    if (author, url) not in selected:
                        messages.append(f"{author} · {previous.get('title') or '公开合集'}：本轮达到来源上限，留待下轮。")
                        continue
                    if not self._is_strategy_service_enabled():
                        return [*messages, "攻略服务已暂停，已停止后续操作。"]
                    client = self._get_guide_client()
                    now = int(time.time())
                    try:
                        target = parse_target(url)
                        if target.kind != "album":
                            raise PublicPageError("invalid_url")
                        history = previous.get("cursor")
                        async with asyncio.timeout(65):
                            scan = await client.scan_album(
                                target, known=set(previous.get("head", [])),
                                history=tuple(history) if history else None,
                            )
                        check_owner(previous.get("owner") or author, str(biz or ""), scan.author, target.biz)
                        state, records = next_update(previous, scan, now=now, automatic=automatic)
                        await self.save_strategy(author, records, synced_at=now)
                        albums[url] = state
                        suffix = "，部分覆盖，后续继续" if state["status"] == "partial" else ""
                        messages.append(f"{author} · {scan.title or '公开合集'}：实时读取 {len(records)} 条{suffix}。")
                    except (PublicPageError, TimeoutError, OSError, ValueError) as exc:
                        code = exc.code if isinstance(exc, PublicPageError) else "timeout" if isinstance(exc, TimeoutError) else "failed"
                        albums[url] = {**previous, "status": code}
                        reason = MESSAGES.get(code, "归属或缓存校验失败")
                        messages.append(f"{author} · {previous.get('title') or '公开合集'}：{reason} 保留原缓存。")
                    albums[url]["last_attempt"] = now
                    slot["albums"] = albums
                    sources[author] = slot
                    await self.put_kv_data(SOURCE_KEY, sources)
                if automatic and self._is_strategy_service_enabled():
                    await self._deliver_public_updates(author, albums, sources)
            return messages or ["没有已登记作者。"]

    async def _deliver_public_updates(self, author, albums, sources):
        status = await self._guide_dict("articles")
        old = dict(status.get(author, {}))
        sent_keys = list(old.get("pushed_aids", []))
        pending = {
            self._get_article_key(row): row
            for state in albums.values()
            for row in state.get("pending", [])
            if row.get("create_time", 0) >= int(time.time()) - RECENT
        }
        handled = set()
        for key, row in sorted(pending.items(), key=lambda pair: pair[1]["create_time"]):
            if key not in sent_keys:
                if not self._is_strategy_service_enabled() or not await self._notify_strategy_article_update(author, row):
                    break
                sent_keys = [*sent_keys, key][-50:]
                old.update(aid=row.get("aid"), title=row["title"], link=row["link"], pushed_aids=sent_keys)
                status[author] = old
                await self.put_kv_data("articles", status)
            handled.add(key)
        if handled:
            for state in albums.values():
                state["pending"] = [row for row in state.get("pending", []) if self._get_article_key(row) not in handled]
            await self.put_kv_data(SOURCE_KEY, sources)

    async def sync_public_strategy_job(self):
        from astrbot.api import logger

        try:
            for line in await self._sync_public_strategies(automatic=True):
                logger.info("公开攻略更新：%s", line)
        except (ValueError, OSError) as exc:
            logger.warning("公开攻略更新已停止：%s", exc)

    async def guide_admin_impl(self, event, action, argument=""):
        if await self._deny_non_admin(event):
            return
        try:
            if action == "status":
                message = await self._guide_status_text(argument.strip())
            elif action == "bind":
                message = await self._guide_bind(argument)
            elif action == "remove":
                message = await self._guide_remove(argument)
            else:
                message = "\n".join(await self._sync_public_strategies(argument.strip()))
        except PublicPageError as exc:
            message = f"攻略操作未完成。{exc}"
        except TimeoutError:
            message = "公开网页读取超时，请稍后手动再试。"
        except ValueError as exc:
            message = str(exc)
        except OSError:
            message = "攻略缓存读取或写入失败，未报告为同步成功。"
        yield event.plain_result(message)
