"""Bounded, searchable local diagnostics; no arbitrary file access."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time


class Logs:
    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def files(self):
        return sorted((p for p in self.directory.glob("workbench.log*")
                       if re.fullmatch(r"workbench\.log(?:\.[1-5])?",p.name)
                       and p.is_file() and not p.is_symlink()),
                      key=lambda p:p.stat().st_mtime)

    def read(self, query="", level="", limit=300):
        if level not in ("","INFO","WARNING","ERROR"):
            raise ValueError("invalid log level")
        needle = query[:200].casefold()
        rows = []
        for path in self.files():
            try:
                with path.open("rb") as f:
                    f.seek(max(0,path.stat().st_size-1048576))
                    lines = f.read(1048576).decode("utf-8",errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                if needle and needle not in line.casefold():
                    continue
                if level and f" {level} " not in line:
                    continue
                rows.append(line[:4000])
        return rows[-min(max(int(limit),1),2000):][::-1]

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
