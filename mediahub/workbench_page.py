"""Assemble the fixed workbench assets once per running application process.

Keep a single inline script and the original execution order. This avoids new
HTTP asset routes, extra authentication rules or partially loaded UI modules.
Application updates restart the process before serving the next revision.
"""
from functools import lru_cache
from pathlib import Path

ROOT=Path(__file__).resolve().parent
ASSETS=(
    (b"/* MEDIAHUB_STYLES */","workbench.css"),
    (b"/* MEDIAHUB_CORE */","workbench-core.js"),
    (b"/* MEDIAHUB_INBOX */","workbench-inbox.js"),
    (b"/* MEDIAHUB_VIEWS */","workbench-views.js"),
)


def assemble(root):
    page=(root/"workbench.html").read_bytes()
    for marker,name in ASSETS:
        if page.count(marker)!=1:
            raise ValueError("invalid workbench asset marker: "+name)
        content=(root/name).read_bytes()
        if not content:
            raise ValueError("empty workbench asset: "+name)
        page=page.replace(marker,content,1)
    return page


@lru_cache(maxsize=2)
def render_page(lan=False):
    page=assemble(ROOT)
    if lan:
        page=page.replace(b'<select id="log-task"', b'<select id="log-task" hidden disabled', 1)
    return page
