from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser

PAGE=Path(__file__).resolve().parents[1]/"mediahub"/"workbench.html"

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
        html=PAGE.read_text(encoding="utf-8")
        parser=IDs()
        parser.feed(html)
        self.assertEqual(len(parser.ids),len(set(parser.ids)))
        for name in re.findall(r'\$\("([^"]+)"\)',html):
            self.assertIn(name,parser.ids)

    def test_javascript_syntax(self):
        node=shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script=re.search(r"<script>(.*?)</script>",PAGE.read_text(encoding="utf-8"),re.S).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"workbench.js"
            path.write_text(script,encoding="utf-8")
            subprocess.run([node,"--check",str(path)],check=True)
