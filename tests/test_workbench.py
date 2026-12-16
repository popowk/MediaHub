from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser

from mediahub.workbench_page import ASSETS, ROOT, assemble, render_page

class IDs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids=[]
    def handle_starttag(self,tag,attrs):
        for key,value in attrs:
            if key=="id":
                self.ids.append(value)

class WorkbenchTest(unittest.TestCase):
    def test_ids_and_static_references(self):
        html=render_page().decode("utf-8")
        parser=IDs()
        parser.feed(html)
        self.assertEqual(len(parser.ids),len(set(parser.ids)))
        for name in re.findall(r'\$\("([^"]+)"\)',html):
            self.assertIn(name,parser.ids)

    def test_javascript_syntax(self):
        node=shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script=re.search(r"<script>(.*?)</script>",render_page().decode("utf-8"),re.S).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"workbench.js"
            path.write_text(script,encoding="utf-8")
            subprocess.run([node,"--check",str(path)],check=True)

    def test_fixed_asset_order_and_cached_page(self):
        from unittest.mock import patch
        render_page.cache_clear()
        self.addCleanup(render_page.cache_clear)
        with patch("mediahub.workbench_page.assemble",wraps=assemble) as assemble_page:
            first=render_page()
            self.assertIs(first,render_page())
            assemble_page.assert_called_once_with(ROOT)
        for marker,name in ASSETS:
            self.assertNotIn(marker,first)
            self.assertIn((ROOT/name).read_bytes(),first)
        script=first.index(b'"use strict";')
        self.assertLess(script,first.index(b"let inboxAccounts=[]"))
        self.assertLess(first.index(b"let inboxAccounts=[]"),first.index(b"function selectNotifications(pane)"))

    def test_missing_marker_or_empty_asset_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"workbench.html").write_bytes(b"no markers")
            with self.assertRaises(ValueError):
                assemble(root)
            (root/"workbench.html").write_bytes(b"".join(marker for marker,_ in ASSETS))
            (root/ASSETS[0][1]).write_bytes(b"")
            with self.assertRaises(ValueError):
                assemble(root)

    def test_xhs_traffic_display_does_not_relabel_or_hide_plays(self):
        node=shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        core=(ROOT/"workbench-core.js").read_text(encoding="utf-8")
        views=(ROOT/"workbench-views.js").read_text(encoding="utf-8")
        functions="\n".join(next(line for line in source.splitlines() if line.startswith("function "+name+"("))
            for source,name in [(core,"reportTraffic"),(views,"catalogTraffic")])
        script='''const assert=require("node:assert/strict");
const fmt=x=>x==null?"—":String(x),conservative=x=>x>0?fmt(x):"—";
const names={plays:"播放",reads:"阅读"},statuses={observed:"已观测"};
'''+functions+'''
assert.equal(catalogTraffic({platform:"xhs",play_count:999}),"999 上游统计（口径待确认）");
assert.equal(catalogTraffic({platform:"xhs",play_count:0}),"暂无流量数据");
assert.equal(catalogTraffic({platform:"xhs",media_type:"video",observed_reads:42,observed_impressions:100}),"42 观看 / 100 曝光");
assert.equal(catalogTraffic({platform:"xhs",observed_plays:0,observed_reads:42}),"0 播放 / 42 阅读");
assert.equal(catalogTraffic({platform:"douyin",play_count:10}),"10");
assert.equal(reportTraffic({platform:"xhs",metrics:{plays:{end:10}}},true)[0],"10 播放");
assert.deepEqual(reportTraffic({platform:"xhs",metrics:{plays:{end:0},reads:{end:42},impressions:{end:100}}},true),["0 播放 / 42 观看/阅读 / 100 曝光","— 播放 / — 观看/阅读 / — 曝光","播放：已观测 / 观看/阅读：已观测 / 曝光：已观测"]);
assert.deepEqual(reportTraffic({platform:"xhs",metrics:{impressions:{end:100,delta:20,status:"observed"}}},false),["100 曝光","20 曝光","播放：未提供 / 曝光：已观测"]);
assert.deepEqual(reportTraffic({platform:"xhs",metrics:{reads:{end:42},plays:{end:null}}},true),["42 观看/阅读","— 观看/阅读","播放：未提供 / 观看/阅读：已观测"]);
assert.deepEqual(reportTraffic({platform:"douyin",metrics:{plays:{end:0}}},true),["0","—","已观测"]);
'''
        subprocess.run([node,"-e",script],check=True)
