"""Offline regression for the formal public-source migration."""

import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from astrbot_plugin_marvelous_snail.core import public_wechat as wx
from astrbot_plugin_marvelous_snail.core.admin_page import SnailAdminPageService
from astrbot_plugin_marvelous_snail.core.code import extract_public_code
from astrbot_plugin_marvelous_snail.core.plugin_base import MarvelousSnailPluginBase
from astrbot_plugin_marvelous_snail.core.public_strategy import SOURCE_KEY, check_owner, source_entries
from astrbot_plugin_marvelous_snail.core.strategy_feature import StrategyFeatureMixin

BIZ = "YWJjZA=="
ALBUM = wx.parse_target("https://mp.weixin.qq.com/mp/appmsgalbum?__biz=YWJjZA%3D%3D&album_id=1234")
PAGE = "https://mp.weixin.qq.com/s/fixtureGuide1"


def entry(number, stamp=None):
    url = "https://mp.weixin.qq.com/s?__biz=YWJjZA%3D%3D&idx=1&sn=" + "a" * 32 + f"&mid={number}"
    return wx.AlbumEntry(wx.parse_target(url), f"攻略 {number}", stamp, str(number), "1")


def scan(*rows, owner="测试作者", connected=True, cursor=None):
    return wx.AlbumScan(1, "测试合集", owner, rows, not cursor, cursor,
                        tuple(row.target.key for row in rows), connected, rows)


class FakeClient:
    def __init__(self):
        self.result = None
        self.calls = []

    async def scan_album(self, target, **kwargs):
        self.calls.append((target, kwargs))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class Guide(StrategyFeatureMixin):
    _validate_data_name = staticmethod(MarvelousSnailPluginBase._validate_data_name)
    _get_author_cache_dir = MarvelousSnailPluginBase._get_author_cache_dir
    _get_author_cache_file = MarvelousSnailPluginBase._get_author_cache_file
    _compact_author_article = MarvelousSnailPluginBase._compact_author_article
    _merge_author_articles = MarvelousSnailPluginBase._merge_author_articles

    def __init__(self, root):
        import asyncio
        self.data_dir = Path(root)
        self._strategy_lock = asyncio.Lock()
        self.kv = {"authors":{"测试作者":BIZ, "无合集作者":"legacy"}, "articles": {}}
        self.client = FakeClient()
        self.enabled = True
        self.sent = []
        self.fail_send = False

    async def get_kv_data(self, key, default):
        return copy.deepcopy(self.kv.get(key, default))

    async def put_kv_data(self, key, value):
        self.kv[key] = copy.deepcopy(value)

    def _is_strategy_service_enabled(self):
        return self.enabled

    def _get_guide_client(self):
        return self.client

    async def _notify_strategy_article_update(self, name, article):
        if self.fail_send:
            return False
        self.sent.append((name, article["aid"]))
        return True


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="snail-public-regression-")
        self.addCleanup(self.directory.cleanup)
        self.plugin = Guide(self.directory.name)
        self.now = int(time.time())
        self.plugin.kv[SOURCE_KEY] = {"测试作者":{"albums":{ALBUM.url:{"owner":"测试作者"}}}}

    async def test_legacy_cache_baseline_delta_and_retry(self):
        p = self.plugin
        file = p._get_author_cache_file("测试作者")
        file.parent.mkdir()
        old = entry(42, self.now - 10)
        file.write_text(json.dumps({
            "synced_at": 123, "extension": True, "num": 1,
            "articles": [{"aid":"42_1", "title":"旧攻略", "link": PAGE, "digest":"原摘要", "extra":"保留"}],
        }), encoding="utf-8")
        p.client.result = scan(old, cursor=("42","1"))
        result = await p._sync_public_strategies(automatic=True)
        self.assertIn("未覆盖", result[-1])
        self.assertFalse(p.sent)
        body = json.loads(file.read_text(encoding="utf-8"))
        self.assertEqual((body["num"], body["articles"][0]["digest"], body["articles"][0]["extra"]), (1,"原摘要","保留"))
        self.assertTrue(body["extension"])
        p.client.result = scan(entry(43, self.now + 1), old)
        p.fail_send = True
        await p._sync_public_strategies(automatic=True)
        self.assertEqual(len(p.kv[SOURCE_KEY]["测试作者"]["albums"][ALBUM.url]["pending"]), 1)
        self.assertEqual(p.client.calls[-1][1]["history"], ("42","1"))
        p.fail_send = False
        await p._sync_public_strategies(automatic=True)
        await p._sync_public_strategies(automatic=True)
        self.assertEqual(p.sent, [("测试作者","43_1")])

    async def test_failed_or_paused_sync_keeps_old_cache_and_checkpoints(self):
        p = self.plugin
        p.client.result = scan(entry(42, self.now - 10), cursor=("42","1"))
        await p._sync_public_strategies(automatic=True)
        file = p._get_author_cache_file("测试作者")
        cache = file.read_bytes()
        p.client.result = wx.PublicPageError("verification",302)
        messages = await p._sync_public_strategies("测试作者", automatic=True)
        self.assertIn("验证", messages[0])
        state = p.kv[SOURCE_KEY]["测试作者"]["albums"][ALBUM.url]
        self.assertEqual((state["status"],state["cursor"]), ("verification",["42","1"]))
        self.assertEqual(cache,file.read_bytes())
        p.enabled = False
        before = len(p.client.calls)
        await p._sync_public_strategies(automatic=True)
        self.assertEqual(len(p.client.calls),before)
        self.assertFalse(p.sent)

    async def test_owner_mismatch_does_not_bind_and_manual_never_pushes(self):
        p = self.plugin
        p.client.result = scan(entry(42,self.now - 10), owner="其他公众号")
        with self.assertRaises(ValueError):
            await p._guide_bind(ALBUM.url + " 未登记者")
        self.assertNotIn("未登记者", p.kv["authors"])
        p.client.result = scan(entry(42,self.now - 10))
        await p._guide_bind(ALBUM.url)
        p.client.result = scan(entry(43,self.now + 1))
        await p._sync_public_strategies("测试作者")
        await p._sync_public_strategies("测试作者",automatic=True)
        self.assertFalse(p.sent)
        await p._guide_remove("测试作者 "+ALBUM.url)
        self.assertFalse((await p.public_strategy_status(p.kv["authors"]))["测试作者"])
        self.assertTrue(p._get_author_cache_file("测试作者").exists())

    async def test_author_admin_renames_without_losing_public_identity_or_sources(self):
        p = self.plugin
        service = SnailAdminPageService(p)
        await service.create_strategy_author({"name": "手工登记"})
        self.assertEqual(p.kv["authors"]["手工登记"], "")
        await p.save_strategy("测试作者", {"title": "旧攻略", "link": PAGE}, manual=True)
        p.kv["articles"]["测试作者"] = {"pushed_aids": ["aid:42_1"]}
        changed = await service.update_strategy_author({"name": "测试作者", "new_name": "新作者名"})
        self.assertTrue(changed["renamed"])
        self.assertEqual(p.kv["authors"]["新作者名"], BIZ)
        self.assertNotIn("测试作者", p.kv["authors"])
        self.assertIn(ALBUM.url, p.kv[SOURCE_KEY]["新作者名"]["albums"])
        self.assertEqual(p.kv["articles"]["新作者名"]["pushed_aids"], ["aid:42_1"])
        self.assertTrue(p._get_author_cache_file("新作者名").is_file())

    async def test_corrupt_cache_is_preserved_and_partial_head_does_not_queue(self):
        p = self.plugin
        p.client.result = scan(entry(42,self.now - 2))
        await p._sync_public_strategies(automatic=True)
        p.client.result = scan(entry(44,self.now + 1), connected=False, cursor=("44","1"))
        await p._sync_public_strategies(automatic=True)
        self.assertFalse(p.sent)
        file = p._get_author_cache_file("测试作者")
        file.write_text("broken file", encoding="utf-8")
        result = await p._sync_public_strategies("测试作者")
        self.assertIn("失败",result[0])
        self.assertEqual(file.read_text(encoding="utf-8"),"broken file")
        self.assertFalse(p.sent)


class ParsingTests(unittest.TestCase):
    def test_code_keeps_legacy_and_recognizes_strong_red_next_to_notice(self):
        modern = """<div id="js_content"><strong style="color: rgb(255, 0, 0);">蜗牛样例</strong>
          <span>*温馨提示：只有上面那行、和文中红字是密令~</span>
          <span style="color: red">无关标记</span></div>"""
        old = '<div id="js_content"><span>快乐蜗牛</span><span>*温馨提示：只有上面那行红字是密令~</span></div>'
        self.assertEqual(extract_public_code(modern), ("蜗牛样例", False))
        self.assertEqual(extract_public_code(old), ("快乐蜗牛", False))
        self.assertEqual(extract_public_code('<span style="color: red">无关标记</span>'), ("", False))

    def test_seed_requires_known_owner_and_cannot_override_opt_out(self):
        first = source_entries("北方方方方","",{})
        self.assertEqual(len(first),2)
        self.assertFalse(source_entries("北方方方方",BIZ,{}))
        self.assertFalse(source_entries("北方方方方","",{"omitted":list(first)}))
        with self.assertRaises(ValueError):
            check_owner("测试作者", BIZ, "测试作者", "otherbiz==")

    def test_redirect_is_checked_before_any_follow_and_canonical_removes_tracking(self):
        target = wx.parse_target(PAGE + "?scene=77")
        self.assertEqual(target.url,PAGE)
        for location, code in (("/mp/wappoc_appmsgcaptcha?tracking=1","verification"),
                               ("https://mp.weixin.qq.com.invalid/s/fixtureGuide1","redirect_external")):
            with self.assertRaises(wx.PublicPageError) as caught:
                wx.redirect_target(PAGE,location,target,302)
            self.assertEqual(caught.exception.code,code)


class PagingTests(unittest.IsolatedAsyncioTestCase):
    async def test_overlap_and_history_checkpoint_scan(self):
        client = wx.WeChatClient(None)
        first, second, third = entry(44), entry(42), entry(41)
        responses = {None: wx.AlbumPage("合集","测试作者",(first,second),("42","1")),
                     ("38","1"):wx.AlbumPage("合集","测试作者",(third,),None)}
        calls=[]
        async def page(_, cursor):
            calls.append(cursor)
            return responses[cursor]
        client.album_page=page
        result = await client.scan_album(ALBUM,known={second.target.key},history=("38","1"))
        self.assertEqual(calls,[None,("38","1")])
        self.assertEqual(len(result.entries),3)
        self.assertEqual(len(result.head_entries),2)
        self.assertTrue(result.complete)

    async def test_repeat_cursor_aborts_instead_of_persisting_bad_page(self):
        client=wx.WeChatClient(None)
        async def page(_, cursor):
            return wx.AlbumPage("合集","测试作者",(entry(42),),("42","1"))
        client.album_page=page
        with self.assertRaises(wx.PublicPageError) as caught:
            await client.scan_album(ALBUM)
        self.assertEqual(caught.exception.code,"pagination")


if __name__=="__main__":
    unittest.main()
