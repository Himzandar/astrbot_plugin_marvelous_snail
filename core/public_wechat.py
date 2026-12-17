"""Fetch and parse public WeChat article and album pages."""

import asyncio
import json
import re
from dataclasses import dataclass
from html import unescape
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import aiohttp
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

HOST = "mp.weixin.qq.com"
ORIGIN = f"https://{HOST}"
MAX_HTML = 12 * 1024 * 1024
MAX_JSON = 2 * 1024 * 1024
PAGE_SIZE = 20
MAX_PAGES = 5
MIN_INTERVAL = 1.5
BLOCK_COOLDOWN = 60
MAX_TEXT = 60_000
MAX_IMAGES = 40

BIZ = r"[A-Za-z0-9+/=]{6,48}"
NUMBER = r"[0-9]{1,24}"
SHORT = r"/s/[A-Za-z0-9_-]{8,100}"
ALBUM_PATH = "/mp/appmsgalbum"
IMAGE_HOSTS = ("mmbiz.qpic.cn", "mmbiz.qlogo.cn", "mmbizurl.cn")
VERIFY = ("wappoc_appmsgcaptcha", "secitptpage", "secitpturl", "checkverify", "captcha", "verifycode")
DELETED = ("该内容已被发布者删除", "此内容已被删除", "此内容已删除", "该内容已删除", "该内容已被删除")
BLOCKS = frozenset({"verification", "login", "blocked", "rate_limit"})

MESSAGES = {
    "invalid_url": "链接格式不受支持，请使用微信文章或公开合集的原始链接。",
    "redirect_missing": "微信返回跳转，但缺少有效目标。",
    "redirect_external": "微信返回站外或不安全跳转，已停止。",
    "redirect_other": "微信返回其他页面跳转，已停止。",
    "redirect_loop": "微信返回重复或多次跳转，已停止。",
    "verification": "微信要求验证码或安全验证，已停止。",
    "login": "微信要求登录或扫码，已停止。",
    "blocked": "微信拒绝访问（HTTP 403 或访问限制），已停止。",
    "rate_limit": "微信限流（HTTP 429），已停止。",
    "cooldown": "公开访问暂处于冷却期，请稍后手动再试。",
    "deleted": "文章或页面已删除或不存在。",
    "network": "公开页面请求失败。",
    "timeout": "公开页面请求超时。",
    "too_large": "公开页面超过实验插件的读取上限。",
    "http": "公开页面返回异常 HTTP 状态。",
    "not_article": "页面没有可识别的公开图文正文。",
    "not_album": "未收到可识别的公开合集列表。",
    "album_error": "微信未返回可用的合集数据。",
    "pagination": "合集分页游标缺失或重复，本轮未写入。",
}


class PublicPageError(Exception):
    def __init__(self, code: str, status: int | None = None):
        self.code = code
        self.status = status
        super().__init__(MESSAGES[code])


@dataclass(frozen=True)
class Target:
    kind: str
    url: str
    biz: str = ""
    number: str = ""

    @property
    def key(self) -> str:
        if self.kind == "article" and self.biz:
            return f"{self.biz}:{self.number}"
        return self.url


@dataclass(frozen=True)
class Part:
    kind: str
    value: str


@dataclass(frozen=True)
class Article:
    target: Target
    title: str
    author: str
    published: int | None
    parts: tuple[Part, ...]
    albums: tuple[Target, ...]
    truncated: bool = False
    publisher_id: str = ""


@dataclass(frozen=True)
class AlbumEntry:
    target: Target
    title: str
    published: int | None
    message_id: str = ""
    item_index: str = ""


@dataclass(frozen=True)
class AlbumPage:
    title: str
    author: str
    entries: tuple[AlbumEntry, ...]
    next_cursor: tuple[str, str] | None


@dataclass(frozen=True)
class AlbumScan:
    pages: int
    title: str
    author: str
    entries: tuple[AlbumEntry, ...]
    complete: bool
    cursor: tuple[str, str] | None
    head: tuple[str, ...]
    connected: bool
    head_entries: tuple[AlbumEntry, ...]


def parse_target(value: str) -> Target:
    value = unescape(value.strip())
    if len(value) > 2048 or any(c.isspace() or ord(c) < 32 for c in value):
        raise PublicPageError("invalid_url")
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != HOST:
            raise PublicPageError("invalid_url")
        if re.fullmatch(SHORT, parsed.path):
            return Target("article", ORIGIN + parsed.path)
        query = parse_qs(parsed.query, max_num_fields=32)
    except ValueError:
        raise PublicPageError("invalid_url") from None

    def field(name: str, pattern: str, default: str = "") -> str:
        items = query.get(name, [default])
        if len(items) != 1 or not re.fullmatch(pattern, items[0]):
            raise PublicPageError("invalid_url")
        return items[0]

    if parsed.path == "/s":
        biz = field("__biz", BIZ)
        mid = field("mid", NUMBER)
        idx = field("idx", r"[0-9]{1,5}")
        sn = field("sn", r"[0-9a-fA-F]{32}").lower()
        params = {"__biz": biz, "mid": mid, "idx": idx, "sn": sn}
        return Target("article", f"{ORIGIN}/s?{urlencode(params)}", biz, f"{mid}:{idx}")
    if parsed.path == ALBUM_PATH:
        action = field("action", r"getalbum", "getalbum")
        biz = field("__biz", BIZ)
        album_id = field("album_id", NUMBER)
        params = {"action": action, "__biz": biz, "album_id": album_id}
        return Target("album", f"{ORIGIN}{ALBUM_PATH}?{urlencode(params)}", biz, album_id)
    raise PublicPageError("invalid_url")


def redirect_target(current_url: str, location: str, original: Target, status: int) -> Target:
    if not location or len(location) > 2048 or "\\" in location:
        raise PublicPageError("redirect_missing", status)
    try:
        destination = urlsplit(urljoin(current_url, location))
    except ValueError:
        raise PublicPageError("redirect_external", status) from None
    if destination.scheme != "https" or destination.netloc.lower() != HOST:
        raise PublicPageError("redirect_external", status)
    path = destination.path.lower()
    if any(marker in path for marker in VERIFY):
        raise PublicPageError("verification", status)
    if any(marker in path for marker in ("login", "qrcode", "scan", "safeoauth")):
        raise PublicPageError("login", status)
    try:
        target = parse_target(destination.geturl())
    except PublicPageError:
        raise PublicPageError("redirect_other", status) from None
    if target.kind != original.kind or (original.biz and target.key != original.key):
        raise PublicPageError("redirect_other", status)
    if not original.biz and not target.biz and target.key != original.key:
        raise PublicPageError("redirect_other", status)
    return target


class WeChatClient:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self._next_request = 0.0
        self._blocked_until = 0.0

    def stop_for(self, code: str) -> None:
        if code in BLOCKS:
            self._blocked_until = asyncio.get_running_loop().time() + BLOCK_COOLDOWN

    async def _get(self, target: Target, extra_query: str = "") -> tuple[str, Target]:
        loop = asyncio.get_running_loop()
        current = target
        limit = MAX_JSON if target.kind == "album" else MAX_HTML
        for redirects in range(2):
            await asyncio.sleep(max(0, self._next_request - loop.time()))
            if self._blocked_until > loop.time():
                raise PublicPageError("cooldown")
            self._next_request = loop.time() + MIN_INTERVAL
            url = current.url + extra_query
            try:
                async with self.session.get(url, allow_redirects=False) as response:
                    status = response.status
                    if 300 <= status < 400:
                        try:
                            redirected = redirect_target(url, response.headers.get("Location", ""), target, status)
                        except PublicPageError as exc:
                            self.stop_for(exc.code)
                            raise
                        if redirects or redirected.url == current.url:
                            raise PublicPageError("redirect_loop", status)
                        current = redirected
                        continue
                    if status != 200:
                        code = {401: "login", 403: "blocked", 404: "deleted", 410: "deleted", 429: "rate_limit"}.get(status, "http")
                        self.stop_for(code)
                        raise PublicPageError(code, status)
                    if response.content_length is not None and response.content_length > limit:
                        raise PublicPageError("too_large", status)
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        if len(data) + len(chunk) > limit:
                            raise PublicPageError("too_large", status)
                        data.extend(chunk)
                    return data.decode("utf-8-sig", errors="replace"), current
            except TimeoutError:
                raise PublicPageError("timeout") from None
            except aiohttp.ClientError:
                raise PublicPageError("network") from None
        raise PublicPageError("redirect_loop")

    async def _parse(self, parser, raw: str, target: Target):
        try:
            return await asyncio.to_thread(parser, raw, target)
        except PublicPageError as exc:
            self.stop_for(exc.code)
            raise

    async def article(self, target: Target) -> Article:
        raw, target = await self._get(target)
        return await self._parse(parse_article, raw, target)

    async def article_html(self, target: Target) -> str:
        raw, actual = await self._get(target)
        await self._parse(parse_article, raw, actual)
        return raw

    async def album_page(self, target: Target, cursor: tuple[str, str] | None) -> AlbumPage:
        params = {"count": PAGE_SIZE, "is_reverse": 1, "f": "json"}
        if cursor:
            params.update(begin_msgid=cursor[0], begin_itemidx=cursor[1])
        raw, _ = await self._get(target, "&" + urlencode(params))
        return await self._parse(parse_album_page, raw, target)

    async def scan_album(self, target: Target, *, known=None, history=None) -> AlbumScan:
        known = known or set()
        latest = {}
        older = {}
        first_keys = ()
        pages = 0
        title = author = ""

        async def walk(start, budget, collected, stop):
            nonlocal pages, title, author, first_keys
            cursor = start
            seen_cursors = {cursor} if cursor else set()
            for _ in range(budget):
                page = await self.album_page(target, cursor)
                if not pages:
                    title, author = page.title, page.author
                    first_keys = tuple(entry.target.key for entry in page.entries)
                elif page.author and page.author != author:
                    raise PublicPageError("album_error")
                pages += 1
                for entry in page.entries:
                    collected.setdefault(entry.target.key, entry)
                cursor = page.next_cursor
                if cursor is None:
                    return None, True
                if cursor in seen_cursors:
                    raise PublicPageError("pagination")
                if any(entry.target.key in stop for entry in page.entries):
                    return cursor, True
                seen_cursors.add(cursor)
            return cursor, False

        # Reserve pages for a previous historical checkpoint without skipping the live head.
        head_budget = MAX_PAGES - 2 if history and known else MAX_PAGES
        head_next, met = await walk(None, head_budget, latest, known)
        connected = met or not known
        if history and met:
            tail, _ = await walk(history, min(2, MAX_PAGES - pages), older, set())
        elif met and known:
            # The unseen historical tail, if any, is tracked separately.
            tail = None
        else:
            tail = head_next
        entries = {**older, **latest}
        return AlbumScan(pages, title, author, tuple(entries.values()), tail is None and connected,
                         tail, first_keys, connected, tuple(latest.values()))


def _bad_page(raw: str, default: str) -> PublicPageError:
    if any(marker in raw for marker in DELETED):
        return PublicPageError("deleted", 200)
    if re.search(r"secitptpage|wappoc_appmsgcaptcha|环境异常.{0,80}(?:验证|操作)|请完成.{0,8}验证", raw, re.I | re.S):
        return PublicPageError("verification", 200)
    if re.search(r"请(?:先)?登录|请扫码登录|请使用微信扫码|请在微信客户端打开", raw):
        return PublicPageError("login", 200)
    if re.search(r"访问受限|暂时无法访问|访问过于频繁|禁止访问", raw):
        return PublicPageError("blocked", 200)
    return PublicPageError(default, 200)


def _clean(value: object, limit: int = 240) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _timestamp(value: object) -> int | None:
    string = str(value or "")
    if re.fullmatch(r"[0-9]{1,10}", string):
        stamp = int(string)
        return stamp if stamp > 0 else None
    return None


def _album_links(soup: BeautifulSoup, raw: str, source: Target) -> tuple[Target, ...]:
    candidates = []
    for node in soup.select('[href*="appmsgalbum"], [data-href*="appmsgalbum"], [data-url*="appmsgalbum"]', limit=32):
        candidates.extend(node.get(name) for name in ("href", "data-href", "data-url"))
    markup = unescape(raw).replace(r"\/", "/").replace(r"\x26", "&").replace(r"\u0026", "&")
    candidates.extend(re.findall(r'(?<![A-Za-z0-9./:-])(?:https?://mp\.weixin\.qq\.com)?/mp/appmsgalbum\?[^<>"\x27\s\\]{1,500}', markup)[:32])
    biz_match = re.search(r"""\b(?:var\s+)?(?:biz|__biz)\s*=\s*["']([A-Za-z0-9+/=]{6,48})["']""", raw)
    biz = source.biz or (biz_match[1] if biz_match else "")
    if biz:
        for node in soup.select("#js_album_panel[data-album-id], .js_album_card[data-album-id], [data-album-id][data-album-title]", limit=16):
            candidates.append(f"{ORIGIN}{ALBUM_PATH}?" + urlencode({"__biz": biz, "album_id": node["data-album-id"]}))
        for match in list(re.finditer(r"""\b(?:var|let|const)\s+album_id\s*=\s*["']?([0-9]{1,24})(?=["';\s])""", raw))[:8]:
            if int(match[1]):
                candidates.append(f"{ORIGIN}{ALBUM_PATH}?" + urlencode({"__biz": biz, "album_id": match[1]}))
    albums = {}
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        try:
            target = parse_target(urljoin(source.url, candidate))
        except (PublicPageError, ValueError):
            continue
        if target.kind == "album" and (not biz or target.biz == biz):
            albums[target.url] = target
    return tuple(albums.values())[:8]


def _image_link(node: Tag, page_url: str) -> str | None:
    value = node.get("data-src") or node.get("data-original") or node.get("src")
    if not isinstance(value, str) or len(value) > 1500:
        return None
    try:
        parsed = urlsplit(urljoin(page_url, value))
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc.lower() not in IMAGE_HOSTS:
        return None
    return parsed._replace(fragment="").geturl()


def parse_article(raw: str, target: Target) -> Article:
    soup = BeautifulSoup(raw, "html.parser")
    body = soup.select_one("#js_content")
    if soup.select_one("#secitptpage, #secitpturl"):
        raise PublicPageError("verification", 200)
    if body is None:
        raise _bad_page(raw, "not_article")
    for node in body.select("script, style, noscript, template"):
        node.decompose()
    title_node = soup.select_one("#activity-name") or soup.select_one('meta[property="og:title"]')
    author_node = soup.select_one("#js_name")
    title = _clean((title_node.get("content") or title_node.get_text(" ", strip=True)) if title_node else "")
    author = _clean(author_node.get_text(" ", strip=True) if author_node else "")
    ct = re.search(r"""\bvar\s+ct\s*=\s*["']?([0-9]{1,10})(?=["';\s])""", raw)
    published = _timestamp(ct[1]) if ct else None
    parts = []
    buffer = []
    images = set()
    remaining = MAX_TEXT
    truncated = False

    def flush() -> None:
        nonlocal remaining, truncated
        text = re.sub(r"\n{3,}", "\n\n", "".join(buffer)).strip()
        buffer.clear()
        if text:
            if len(text) > remaining:
                truncated = True
            if remaining:
                parts.append(Part("text", text[:remaining]))
                remaining -= min(remaining, len(text))

    for node in body.descendants:
        if isinstance(node, NavigableString) and not isinstance(node, Comment):
            buffer.append(str(node))
        elif isinstance(node, Tag) and node.name == "img":
            image = _image_link(node, target.url)
            if image and image not in images:
                if len(images) == MAX_IMAGES:
                    truncated = True
                    continue
                flush()
                images.add(image)
                parts.append(Part("image", image))
        elif isinstance(node, Tag) and node.name in {"p", "section", "div", "br", "li", "blockquote", "tr"}:
            buffer.append("\n")
    flush()
    if not parts:
        raise _bad_page(raw, "not_article")
    canonical_node = soup.select_one('link[rel="canonical"][href], meta[property="og:url"][content]')
    if not target.biz and canonical_node:
        try:
            canonical = parse_target(canonical_node.get("href") or canonical_node.get("content"))
            if canonical.kind == "article" and canonical.biz:
                target = canonical
        except PublicPageError:
            pass
    biz_match = re.search(r"""\b(?:biz|__biz)\s*=\s*["']([A-Za-z0-9+/=]{6,48})["']""", raw)
    publisher_id = target.biz or (biz_match[1] if biz_match else "")
    return Article(target, title or "微信公众号文章", author, published, tuple(parts),
                   _album_links(soup, raw, target), truncated, publisher_id)


def parse_album_page(raw: str, target: Target) -> AlbumPage:
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise _bad_page(raw, "not_album") from None
    base = payload.get("base_resp") if isinstance(payload, dict) else None
    if not isinstance(base, dict) or str(base.get("ret")) != "0":
        raise _bad_page(_clean(base.get("err_msg") if isinstance(base, dict) else ""), "album_error")
    album = payload.get("getalbum_resp")
    if not isinstance(album, dict) or str(album.get("continue_flag")) not in {"0", "1"}:
        raise PublicPageError("not_album", 200)
    rows = album.get("article_list")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or len(rows) > PAGE_SIZE * 3:
        raise PublicPageError("not_album", 200)
    entries = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("url"), str):
            continue
        try:
            article = parse_target(urljoin(target.url, row["url"]))
        except (PublicPageError, ValueError):
            continue
        if article.kind == "article" and (not article.biz or target.biz == article.biz):
            mid, idx = str(row.get("msgid", "")), str(row.get("itemidx", ""))
            if not (re.fullmatch(NUMBER, mid) and re.fullmatch(r"[0-9]{1,5}", idx)):
                mid = idx = ""
            entries.append(AlbumEntry(article, _clean(row.get("title")), _timestamp(row.get("create_time")), mid, idx))
    if rows and not entries:
        raise PublicPageError("not_album", 200)
    next_cursor = None
    if str(album.get("continue_flag")) == "1":
        last = rows[-1] if rows else None
        if not isinstance(last, dict):
            raise PublicPageError("pagination", 200)
        mid, idx = str(last.get("msgid", "")), str(last.get("itemidx", ""))
        if not re.fullmatch(NUMBER, mid) or not re.fullmatch(r"[0-9]{1,5}", idx):
            raise PublicPageError("pagination", 200)
        next_cursor = (mid, idx)
    info = album.get("base_info")
    info = info if isinstance(info, dict) else {}
    return AlbumPage(_clean(info.get("title")), _clean(info.get("nickname")), tuple(entries), next_cursor)
