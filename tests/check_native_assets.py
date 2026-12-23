"""Validate the exact upstream revision's generated UI, without installing or shipping it."""
from html.parser import HTMLParser
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from mediahub.native_gateway import adapt_inbox_asset,adapt_text,embed_document

class Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls=[]
        self.tabs=set()
    def handle_starttag(self,tag,attrs):
        values=dict(attrs)
        if values.get("data-tab"):
            self.tabs.add(values["data-tab"])
        if tag=="script" and values.get("src"):
            self.urls.append(values["src"])
        elif tag=="link" and values.get("href"):
            self.urls.append(values["href"])

def main():
    root=Path(sys.argv[1])
    raw=(root/"index.html").read_bytes()
    original=Assets()
    original.feed(raw.decode("utf-8"))
    adapted=Assets()
    transformed=embed_document(adapt_text(raw,"text/html"))
    assert b"mediahub-embed-style" in transformed and b"CreatorHub" in transformed
    adapted.feed(transformed.decode("utf-8"))
    assert original.urls and len(original.urls)==len(adapted.urls)
    assert {"growth-monitor","feed-collections"}<=original.tabs and original.tabs==adapted.tabs
    assert b'data-panel="feed-collections"' in transformed
    assert b'data-panel="growth-monitor"' in transformed
    # New growth monitor must remain reachable in both navigation modes.
    assert b'.navitem[data-tab="growth-monitor"]' not in transformed.split(b'<style id="mediahub-embed-style">',1)[1].split(b'</style>',1)[0]
    for before,after in zip(original.urls,adapted.urls):
        if before.startswith("/static/"):
            assert after=="/creatorhub"+before,(before,after)
            assert (root/urlsplit(before).path.removeprefix("/static/")).is_file(),before
        else:
            assert before==after,(before,after)
    with tempfile.TemporaryDirectory() as tmp:
        for path in sorted(root.glob("*.js")):
            converted=adapt_text(path.read_bytes(),"text/javascript")
            if path.name=="workbench.js":
                converted=adapt_inbox_asset(converted)
                assert converted.count(b"window.MediaHubInbox.ensure()")==1
                assert b"je&&$(je)" in converted or b"Ce&&j(Ce)" in converted
                assert adapt_inbox_asset(converted)==converted
            assert b"/creatorhub/creatorhub/" not in converted,path.name
            destination=Path(tmp)/path.name
            destination.write_bytes(converted)
            subprocess.run(["node","--check",str(destination)],check=True)
            print("Verified",path.name,len(converted))
    print("Verified upstream HTML asset routing and JavaScript syntax")

if __name__=="__main__":
    main()
