"""Official GitHub release metadata; optional HTTPS mirror for asset transfer only."""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import zipfile

from . import __version__
from .maintenance_handoff import atomic

API = "https://api.github.com/repos/popowk/MediaHub/releases"
DOWNLOAD = "https://github.com/popowk/MediaHub/releases/download/"
ASSET = "mediahub-source.zip"
MAX_SIZE = 50*1024*1024
ROOT = Path(__file__).resolve().parents[1]

def current_version():
    marker = ROOT / "release-info.json"
    try:
        tag = json.loads(marker.read_text(encoding="utf-8"))["tag"]
        if isinstance(tag, str) and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?", tag):
            return tag.lstrip("v")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return __version__

def version_tuple(tag):
    match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)",tag)
    return tuple(map(int,match.groups())) if match else None


def get_json(url):
    request = Request(url,headers={"Accept":"application/vnd.github+json","User-Agent":"MediaHub-Updater"})
    with urlopen(request,timeout=20) as response:
        raw = response.read(2*1024*1024+1)
    if len(raw)>2*1024*1024:
        raise ValueError("release metadata too large")
    return json.loads(raw)

def default_channel():
    return "dev" if "-dev" in current_version() else "stable"


class UpdatePreferences:
    """Non-secret local updater configuration, independent of the code version."""
    def __init__(self, directory):
        self.path = Path(directory)/"update-settings.json"

    def read(self):
        try:
            data=json.loads(self.path.read_text(encoding="utf-8"))
            return self.validate(data.get("channel"), data.get("proxy", ""))
        except (OSError, ValueError, TypeError, AttributeError):
            return {"channel":default_channel(),"proxy":""}

    @staticmethod
    def validate(channel, proxy):
        if channel not in ("stable","dev"):
            raise ValueError("invalid update channel")
        if not isinstance(proxy,str) or len(proxy)>500 or any(ord(c)<32 for c in proxy):
            raise ValueError("update proxy must be an HTTPS prefix")
        proxy=proxy.strip().rstrip("/")
        transfer_url(DOWNLOAD,proxy)
        return {"channel":channel,"proxy":proxy}

    def save(self, channel, proxy):
        data=self.validate(channel,proxy)
        atomic(self.path,data)
        return data


def release(channel="stable"):
    if channel not in ("stable","dev"):
        raise ValueError("invalid update channel")
    current = current_version()
    releases = get_json(API+"?per_page=100")
    if not isinstance(releases,list):
        raise ValueError("invalid release metadata")
    # GitHub listing order is not a reliable version order.
    # Prefer numerical version, then publication time for legacy hash tags.
    def rank(item):
        version = version_tuple(item.get("tag_name","")) or (0,0,0)
        published = item.get("published_at") or item.get("created_at") or ""
        return (version,published)
    for item in sorted((x for x in releases if isinstance(x,dict)),key=rank,reverse=True):
        if item.get("draft") or bool(item.get("prerelease")) != (channel=="dev"):
            continue
        tag = item.get("tag_name","")
        if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-dev(?:\.[0-9a-f]{12})?)?",tag):
            continue
        for asset in item.get("assets",[]):
            if asset.get("name") != ASSET:
                continue
            digest = asset.get("digest","") or ""
            url = asset.get("browser_download_url","")
            size = asset.get("size")
            if not re.fullmatch(r"sha256:[0-9a-fA-F]{64}",digest):
                continue
            if url != DOWNLOAD+tag+"/"+ASSET or type(size) is not int or not 0<size<=MAX_SIZE:
                continue
            if version_tuple(tag) < version_tuple(current):
                continue
            if version_tuple(tag)==version_tuple(current) and channel=="dev" and "-dev" not in current:
                continue
            return {"current":current,"tag":tag,"channel":channel,"size":size,
                    "digest":digest.lower(),"url":url,"published_at":item.get("published_at"),
                    "available":tag.lstrip("v")!=current}
    return {"current":current,"channel":channel,"available":False,"message":"所选渠道没有可用的新版本；请检查更新渠道"}

def transfer_url(url, proxy=""):
    if not proxy:
        return url
    p = urlsplit(proxy)
    if p.scheme!="https" or not p.hostname or p.username or p.password or p.query or p.fragment or any(c.isspace() for c in proxy):
        raise ValueError("update proxy must be an HTTPS prefix")
    return proxy.rstrip("/")+"/"+url

def inspect_archive(path):
    with zipfile.ZipFile(path) as z:
        members=z.infolist()
        names=set()
        aliases=set()
        file_paths=set()
        parent_paths=set()
        total=0
        for info in members:
            name=info.filename
            parts=name.rstrip("/").split("/")
            if not name or name.startswith("/") or "\\" in name or any(x in ("",".","..") for x in parts):
                raise ValueError("unsafe update archive path")
            if any(any(c in x for c in ':<>"|?*\x00') or any(ord(c)<32 for c in x) or x.rstrip(" .")!=x or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?",x,re.I) for x in parts):
                raise ValueError("unsafe update archive path")
            alias="/".join(x.casefold() for x in parts)
            if alias in aliases:
                raise ValueError("duplicate update archive member")
            aliases.add(alias)
            parent_paths.update("/".join(parts[:i]).casefold() for i in range(1,len(parts)))
            if not info.is_dir():
                file_paths.add(alias)
            if info.external_attr>>16 & 0o170000 == 0o120000:
                raise ValueError("update archive contains symlink")
            if parts[0].casefold() in {"data",".upstream",".git","logs",".venv"}:
                raise ValueError("update archive contains protected local data")
            if name in names:
                raise ValueError("duplicate update archive member")
            names.add(name)
            total += info.file_size
            if total > 100*1024*1024 or len(names)>10000:
                raise ValueError("update archive too large")
        if file_paths & parent_paths:
            raise ValueError("unsafe update archive path")
        if not {"bootstrap.py","mediahub/__init__.py"}.issubset(names):
            raise ValueError("update archive missing application files")
        if z.testzip() is not None:
            raise ValueError("update archive CRC mismatch")

def file_sha256(path):
    digest=hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b""):
            digest.update(chunk)
    return digest.hexdigest()


def stage(directory: Path, channel="stable", proxy=""):
    info=release(channel)
    if not info.get("available"):
        return info
    root=Path(directory)/"updates"
    root.mkdir(parents=True,exist_ok=True)
    target=root/(info["tag"]+"-"+info["digest"][7:19]+".zip")
    url=transfer_url(info["url"],proxy)
    # Only reuse an exact, verified asset from fresh official metadata.
    # A corrupt or incomplete local file is never treated as staged.
    try:
        if (not target.is_symlink() and target.is_file()
                and target.stat().st_size==info["size"]
                and "sha256:"+file_sha256(target)==info["digest"]):
            inspect_archive(target)
            return {**info,"staged":True,"filename":target.name,"reused":True}
    except (OSError,ValueError,zipfile.BadZipFile):
        pass
    digest=hashlib.sha256()
    size=0
    with tempfile.NamedTemporaryFile(dir=root,suffix=".partial",delete=False) as f:
        temp=Path(f.name)
    try:
        # Resume once within this download, never trust partial files across
        # sessions. The official size and SHA-256 remain authoritative.
        for attempt in range(2):
            headers={"User-Agent":"MediaHub-Updater","Accept-Encoding":"identity"}
            if size:
                headers["Range"]=f"bytes={size}-"
            request=Request(url,headers=headers)
            try:
                with urlopen(request,timeout=30) as response:
                    if urlsplit(response.geturl()).scheme!="https":
                        raise ValueError("update transport must remain HTTPS")
                    status=getattr(response,"status",200)
                    if status==206:
                        expected=f"bytes {size}-{info['size']-1}/{info['size']}"
                        if not size or response.headers.get("Content-Range")!=expected:
                            raise ValueError("invalid update range response")
                    elif status==200:
                        # Some proxies ignore Range. Safely restart rather than
                        # appending a second copy of the archive.
                        size=0
                        digest=hashlib.sha256()
                    else:
                        raise ValueError("unexpected update HTTP status")
                    with temp.open("ab" if size else "wb") as f:
                        while True:
                            interrupted=None
                            try:
                                chunk=response.read(256*1024)
                            except http.client.IncompleteRead as exc:
                                # HTTPResponse may report bytes already received
                                # in the exception rather than returning them.
                                # Preserve them for the single bounded resume.
                                chunk=exc.partial
                                interrupted=exc
                            if chunk:
                                if size+len(chunk)>info["size"] or size+len(chunk)>MAX_SIZE:
                                    raise ValueError("update size mismatch")
                                f.write(chunk)
                                digest.update(chunk)
                                size+=len(chunk)
                            if interrupted is not None:
                                raise interrupted
                            if not chunk:
                                break
            except HTTPError:
                # Respect server limits and explicit HTTP failures.
                raise
            except (URLError, TimeoutError, ConnectionError, http.client.IncompleteRead):
                if attempt or size==info["size"]:
                    raise
                continue
            if size==info["size"]:
                break
        if size!=info["size"] or "sha256:"+digest.hexdigest()!=info["digest"]:
            raise ValueError("update SHA-256 or size mismatch")
        inspect_archive(temp)
        temp.replace(target)
        return {**info,"staged":True,"filename":target.name}
    finally:
        temp.unlink(missing_ok=True)
