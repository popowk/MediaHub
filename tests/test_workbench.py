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
