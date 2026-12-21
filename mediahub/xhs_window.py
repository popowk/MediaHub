"""Keep unattended local XHS work in its own minimized Chromium window."""
from __future__ import annotations
import asyncio
from contextlib import suppress


def unattended(manager,identity,context):
    # A manual account lease owns its entire window, including any shared tabs.
    if getattr(identity,"platform",None)!="xhs" or context is None:
        return False
    try:
        from app import runtime
        from app.services import login_sessions
        key=identity.key
        return (manager._contexts.get(key) is context and
                manager._backend_by_key.get(key) in ("cdp","patchright") and
                not login_sessions._lease_is_alive(runtime.open_browsers.get(identity.account_id)))
    except (ImportError,AttributeError,TypeError):
        return False


async def minimize(manager,identity,context,page):
    """Target the actual account page, never the foreground application or a title."""
    if not unattended(manager,identity,context):
        return False
    try:
        state=await manager._chromium_window_state(context,page)
        if state=="minimized":
            return True
        if state not in ("normal","maximized") or not unattended(manager,identity,context):
            return False
        return await manager._set_chromium_window_state(context,page,"minimized")
    except Exception:
        return False


async def background_tab(context,anchor):
    """Open a disposable tab without activating it, matching the exact new target."""
    session=await context.new_cdp_session(anchor)
    target=None
    try:
        old=set(context.pages)
        reply=await session.send("Target.createTarget",{"url":"about:blank","background":True})
        target=reply["targetId"]
        deadline=asyncio.get_running_loop().time()+2
        while True:
            for page in list(context.pages):
                if page in old or page.is_closed():
                    continue
                candidate=await context.new_cdp_session(page)
                try:
                    info=await candidate.send("Target.getTargetInfo")
                    if info["targetInfo"]["targetId"]==target:
                        target=None
                        return page
                finally:
                    with suppress(Exception):
                        await candidate.detach()
            if asyncio.get_running_loop().time()>=deadline:
                raise TimeoutError("background tab unavailable")
            await asyncio.sleep(.04)
    finally:
        if target:
            with suppress(Exception):
                await session.send("Target.closeTarget",{"targetId":target})
        with suppress(Exception):
            await session.detach()


# Apply after the exact pinned browser-manager observer stages. Leave foreground
# login, manual browser restore, and external browser backends unchanged.
WINDOW_EDITS=(
    ('''                if not foreground and not is_adspower:
                    bg_pids = self._browser_pids_for_key(identity.key)''',
     '''                quiet_xhs = False
                if not foreground and not is_adspower and identity.platform == "xhs":
                    from mediahub.xhs_window import minimize
                    quiet_xhs = await minimize(self, identity, context, page)
                if not foreground and not is_adspower and not quiet_xhs:
                    bg_pids = self._browser_pids_for_key(identity.key)'''),
    ('''                if not foreground and not is_adspower and snapshot is not None:
                    if not bg_pids:''',
     '''                if not foreground and not is_adspower and not quiet_xhs and snapshot is not None:
                    if not bg_pids:'''),
)
