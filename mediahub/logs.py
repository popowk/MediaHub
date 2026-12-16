"""Bounded, searchable local diagnostics; no arbitrary file access."""
from __future__ import annotations

from pathlib import Path
import re
import json
import time


LOG_PAGE_DEFAULT=1000
LOG_PAGE_MAX=2000


def page_limit(value):
    if not isinstance(value,str) or not re.fullmatch(r"[0-9]{1,6}",value):
        return LOG_PAGE_DEFAULT
    return min(LOG_PAGE_MAX,max(1,int(value)))


class Logs:
    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def files(self):
        found=[]
        for p in self.directory.glob("workbench.log*"):
            if not re.fullmatch(r"workbench\.log(?:\.(?:[1-9]|1[0-9]|20))?",p.name):
                continue
            try:
                if p.is_file() and not p.is_symlink():
                    found.append((p.stat().st_mtime,p))
            except OSError:
                # A rotating log can disappear between directory listing and stat.
                continue
        return [p for _,p in sorted(found,key=lambda item:item[0])]

    def read(self, query="", level="", limit=LOG_PAGE_DEFAULT, mode="all", task=""):
        if mode not in ("all","normal","detail"):
            raise ValueError("invalid log mode")
        if task not in ("","comment_collect","comment_delivery","dm_collect","dm_realtime","dm_queue_scan","dm_delivery","dm_send","work_sync","interaction_delivery","interaction_collect") or (task and mode=="normal"):
            raise ValueError("invalid log task")
        if level not in ("","INFO","WARNING","ERROR"):
            raise ValueError("invalid log level")
        needle = query[:200].casefold()
        count=min(max(int(limit),1),LOG_PAGE_MAX)
        rows = []
        incidents=set()
        for path in reversed(self.files()):
            try:
                with path.open("rb") as f:
                    start=max(0,f.seek(0,2)-1048576)
                    if start:
                        f.seek(start-1)
                        if f.read(1)!=b"\n":
                            f.readline(1048576)
                    else:
                        f.seek(0)
                    lines = f.read(1048576).decode("utf-8",errors="replace").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                diagnostic = bool(re.search(r" (?:INFO|WARNING|ERROR) (?:detail |runtime detail |interaction detail |failure |HTTP trace |CreatorHub inbox sync )",line))
                if mode == "detail" and not diagnostic:
                    continue
                if mode == "normal" and re.search(r" (?:INFO|WARNING|ERROR) detail ",line):
                    continue
                if task:
                    marker=line.find(" INFO detail ")
                    if marker>=0:
                        try:
                            event=json.loads(line[marker+13:])
                        except (ValueError,TypeError):
                            continue
                        if not isinstance(event,dict) or event.get("task")!=task:
                            continue
                        incident=event.get("incident")
                        if isinstance(incident,str) and re.fullmatch(r"[a-f0-9]{12}",incident):
                            incidents.add(incident)
                    else:
                        failure_marker=line.find(" ERROR failure ")
                        if failure_marker<0:
                            continue
                        try:
                            event=json.loads(line[failure_marker+len(" ERROR failure "):])
                        except (ValueError,TypeError):
                            continue
                        incident=event.get("incident") if isinstance(event,dict) else None
                        if not isinstance(incident,str) or incident not in incidents:
                            continue
                if needle and needle not in line.casefold():
                    continue
                if level and f" {level} " not in line:
                    continue
                rows.append(line[:4000])
                if len(rows)>=count:
                    return rows
        return rows

    def prune(self, days=7):
        cutoff = time.time()-days*86400
        count = 0
        for path in self.files():
            if path.name == "workbench.log":
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    count += 1
            except OSError:
                pass
        return count

    def clear(self, logger):
        # Close/reopen via the existing handler, serialize with log writes.
        handlers = [h for h in logger.handlers if getattr(h,"baseFilename",None)]
        for h in handlers:
            h.acquire()
        try:
            for h in handlers:
                if h.stream:
                    h.stream.close()
                    h.stream = None
            for p in self.files():
                p.unlink(missing_ok=True)
        finally:
            for h in reversed(handlers):
                h.release()
