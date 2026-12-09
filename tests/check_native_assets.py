"""Validate the exact upstream revision's generated UI, without installing or shipping it."""
from html.parser import HTMLParser
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from mediahub.native_gateway import adapt_text,embed_document

class Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls=[]
    def handle_starttag(self,tag,attrs):
        values=dict(attrs)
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
    for before,after in zip(original.urls,adapted.urls):
        if before.startswith("/static/"):
            assert after=="/creatorhub"+before,(before,after)
            assert (root/urlsplit(before).path.removeprefix("/static/")).is_file(),before
        else:
            assert before==after,(before,after)
    with tempfile.TemporaryDirectory() as tmp:
        for path in sorted(root.glob("*.js")):
            converted=adapt_text(path.read_bytes(),"text/javascript")
            assert b"/creatorhub/creatorhub/" not in converted,path.name
            destination=Path(tmp)/path.name
            destination.write_bytes(converted)
            subprocess.run(["node","--check",str(destination)],check=True)
            print("Verified",path.name,len(converted))
    print("Verified upstream HTML asset routing and JavaScript syntax")

if __name__=="__main__":
    main()
