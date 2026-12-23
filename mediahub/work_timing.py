"""Stage timestamps for one upstream account-work sync."""
from contextvars import ContextVar
from time import time_ns


_page_stages = ContextVar("mediahub_work_page_stages", default=None)


def epoch_ms():
    return time_ns() // 1_000_000


def track_verified_page(reader, stages):
    async def read():
        # Bind inside the callback, including when the engine schedules its own task.
        token = _page_stages.set(stages)
        try:
            return await reader()
        finally:
            _page_stages.reset(token)
    return read


def mark_creator_exclusions(scheduled, missing_id):
    stages = _page_stages.get()
    if stages is not None:
        if scheduled:
            stages["ks_scheduled_rows"] = scheduled
        if missing_id:
            stages["ks_missing_id"] = missing_id
        return True
    return False


def mark_incomplete_rows(count):
    stages = _page_stages.get()
    if stages is not None and type(count) is int and count > 0:
        stages["ks_omitted_rows"] = count
        return True
    return False


def mark_first_verified_page():
    stages = _page_stages.get()
    if stages is not None and "first_verified_page_ms" not in stages:
        stages["first_verified_page_ms"] = epoch_ms()
