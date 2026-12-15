"""Regression for the pinned upstream private-message closure repair."""
import asyncio
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bootstrap import (repair_dm_messages, DM_SCOPE_OLD, DM_SCOPE_NEW, DM_HISTORY_OLD,
                       DM_HISTORY_NEW, DM_CHANNELS_OLD, DM_CHANNELS_NEW,
                       repair_dm_scope as repair_v013_scope, repair_dm_channels as repair_v013_channels,
                       repair_dm_history as repair_v013_history, current_dm_edits, canonical_current_dm)

# Retain coverage for the legacy migration recognizer; v0.13 fixes the
# closure bug itself and uses separately versioned replacements.
def repair_dm_scope(root):
    return repair_dm_messages(root, DM_SCOPE_OLD, DM_SCOPE_NEW)

def repair_dm_history(root):
    return repair_dm_messages(root, DM_HISTORY_OLD, DM_HISTORY_NEW)

def repair_dm_channels(root):
    return repair_dm_messages(root, DM_CHANNELS_OLD, DM_CHANNELS_NEW)

# Synthetic minimal reproduction, not upstream source.
FIXTURE = b'''async def sync_demo(mode):
    effective_mode = mode
    source = "initial"
    async def _fetch_conversations():
        nonlocal source
        if effective_mode == "api":
            effective_mode = "browser"
        source = effective_mode
        return source
    return await _fetch_conversations()
'''


class DmScopeRepairTest(unittest.TestCase):
    def test_repair_is_idempotent_and_works_on_both_line_endings(self):
        sha=hashlib.sha1(b"blob "+str(len(FIXTURE)).encode()+b"\0"+FIXTURE).hexdigest()
        for ending in (b"\n",b"\r\n"):
            with self.subTest(ending=ending), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                target=root/"app"/"api"/"messages.py"
                target.parent.mkdir(parents=True)
                raw=FIXTURE.replace(b"\n",ending)
                target.write_bytes(raw)
                original={}
                exec(compile(raw,"fixture","exec"),original)
                with self.assertRaises(UnboundLocalError):
                    asyncio.run(original["sync_demo"]("api"))
                with patch("bootstrap.DM_SCOPE_ORIGINAL_SHA",sha):
                    self.assertEqual(repair_dm_scope(root),"applied")
                    fixed=target.read_bytes()
                    self.assertEqual(repair_dm_scope(root),"already_fixed")
                    self.assertEqual(target.read_bytes(),fixed)
                    self.assertEqual(fixed,raw.replace(b"nonlocal source",b"nonlocal source, effective_mode"))
                    namespace={}
                    exec(compile(fixed,"fixture","exec"),namespace)
                    self.assertEqual(asyncio.run(namespace["sync_demo"]("api")),"browser")
                    self.assertEqual(asyncio.run(namespace["sync_demo"]("hybrid")),"hybrid")

    def test_unknown_local_edits_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            target=root/"app"/"api"/"messages.py"
            target.parent.mkdir(parents=True)
            self.assertEqual(repair_dm_scope(root),"skipped_missing_or_unsafe")
            raw=FIXTURE+b"# local change\n"
            target.write_bytes(raw)
            self.assertEqual(repair_dm_scope(root),"skipped_unrecognized_source")
            self.assertEqual(target.read_bytes(),raw)


class DmSyncDiagnosticTest(unittest.TestCase):
    def test_only_safe_counts_and_fixed_status_are_retained(self):
        from mediahub.native_gateway import dm_sync_result
        self.assertEqual(dm_sync_result(200,b'{"ok":true,"fetched":0,"added":0,"source":"api","text":"private"}'),
                         {"http_status":200,"fetched":0,"added":0,"source":"api","state":"empty"})
        self.assertEqual(dm_sync_result(200,b'{"ok":true,"skipped":true,"fetched":0,"reason":"private"}')["state"],"deferred")
        self.assertEqual(dm_sync_result(200,b'{"ok":true,"fetched":4,"messages":3}')["state"],"collected")
        self.assertEqual(dm_sync_result(400,b'{"detail":"logged_out: secret"}'),
                         {"http_status":400,"state":"login_required"})
        self.assertEqual(dm_sync_result(503,b'{"detail":"secret"}')["state"],"unavailable")
        self.assertEqual(dm_sync_result(502,b'invalid')["state"],"invalid_response")

class DmHistoryRepairTest(unittest.TestCase):
    def test_preserve_history_patch_and_scope_migration(self):
        # Synthetic function with the exact guarded deletion fragment.
        fixture=FIXTURE+b"\ndef replace_history(msgs, platform, s, account_id, conv_id):\n    if True:\n"+DM_HISTORY_OLD+b"    return True\n"
        sha=hashlib.sha1(b"blob "+str(len(fixture)).encode()+b"\0"+fixture).hexdigest()
        for ending in (b"\n",b"\r\n"):
            for old_install in (False,True):
                with self.subTest(ending=ending,old_install=old_install), tempfile.TemporaryDirectory() as tmp:
                    root=Path(tmp)
                    target=root/"app"/"api"/"messages.py"
                    target.parent.mkdir(parents=True)
                    target.write_bytes(fixture.replace(b"\n",ending))
                    with patch("bootstrap.DM_SCOPE_ORIGINAL_SHA",sha):
                        if old_install:
                            self.assertEqual(repair_dm_scope(root),"applied")
                        self.assertEqual(repair_dm_history(root),"applied")
                        self.assertEqual(repair_dm_history(root),"already_fixed")
                        raw=target.read_bytes()
                        self.assertIn(DM_HISTORY_NEW.replace(b"\n",ending),raw)
                        if old_install:
                            self.assertEqual(repair_dm_scope(root),"already_fixed")
                        self.assertEqual(target.read_bytes(),raw)
                        compile(raw,"fixture","exec")
                        # No unrelated local edits may be overwritten.
                        target.write_bytes(raw+b"# unrelated local change"+ending)
                        self.assertEqual(repair_dm_history(root),"skipped_unrecognized_source")
                        self.assertTrue(target.read_bytes().endswith(b"# unrelated local change"+ending))

    def test_douyin_patch_only_deletes_placeholders(self):
        import types
        class Column:
            def __init__(self,key): self.key=key
            def __eq__(self,value):
                return lambda row:getattr(row,self.key)==value
            def like(self,value):
                return lambda row:getattr(row,self.key).startswith(value.rstrip("%"))
        model=types.SimpleNamespace(**{name:Column(name) for name in ("account_id","platform","conv_id","msg_id")})
        class Query:
            def where(self,*predicates):
                self.predicates=predicates
                return self
        class Session:
            def __init__(self):
                self.rows=[types.SimpleNamespace(account_id=1,platform="douyin",conv_id="c",msg_id=m) for m in ("old","last:c","new")]
                self.rows.append(types.SimpleNamespace(account_id=2,platform="douyin",conv_id="c",msg_id="last:c"))
            def exec(self,q):
                return types.SimpleNamespace(all=lambda:[r for r in self.rows if all(f(r) for f in q.predicates)])
            def delete(self,r): self.rows.remove(r)
        ns={"DmMessage":model,"select":lambda _:Query()}
        exec(compile(b"def refresh(msgs, platform, s, account_id, conv_id):\n    if True:\n"+DM_HISTORY_NEW,"fixture","exec"),ns)
        session=Session()
        ns["refresh"]([1],"douyin",session,1,"c")
        self.assertEqual([(r.account_id,r.msg_id) for r in session.rows],[(1,"old"),(1,"new"),(2,"last:c")])
        ns["refresh"]([1],"douyin",session,1,"c")
        self.assertEqual(len(session.rows),3)

class VideoChannelPatchTest(unittest.TestCase):
    def test_all_three_verified_patches_coexist_and_are_idempotent(self):
        fixture=(FIXTURE+b"\nasync def sync_video(platform, account_id):\n"+DM_CHANNELS_OLD+
                 b"    return None\n"+
                 b"\ndef replace_history(msgs, platform, s, account_id, conv_id):\n    if True:\n"+
                 DM_HISTORY_OLD+b"    return True\n")
        sha=hashlib.sha1(b"blob "+str(len(fixture)).encode()+b"\0"+fixture).hexdigest()
        for ending in (b"\n",b"\r\n"):
            with tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                target=root/"app"/"api"/"messages.py"
                target.parent.mkdir(parents=True)
                target.write_bytes(fixture.replace(b"\n",ending))
                with patch("bootstrap.DM_SCOPE_ORIGINAL_SHA",sha):
                    for repair in (repair_dm_scope,repair_dm_history,repair_dm_channels):
                        self.assertEqual(repair(root),"applied")
                    for repair in (repair_dm_scope,repair_dm_history,repair_dm_channels):
                        self.assertEqual(repair(root),"already_fixed")
                    self.assertIn(DM_CHANNELS_NEW.replace(b"\n",ending),target.read_bytes())
                    compile(target.read_bytes(),"fixture","exec")
                    target.write_bytes(target.read_bytes()+b"# local edit"+ending)
                    self.assertEqual(repair_dm_channels(root),"skipped_unrecognized_source")

class V013DmRepairTest(unittest.TestCase):
    def test_exact_replacements_preserve_new_scope_and_explicit_channels_gate(self):
        import bootstrap
        signature,gate,channels,history,stream,nickname,loop=(before for before,_ in current_dm_edits())
        # A syntactically valid miniature of the v0.13 coroutine layout.
        fixture=(signature+b"\n    with get_session() as s:\n        dm_transport = (\n            resolve_transport()\n"
                 +gate+b"\n        )\n    async def execute():\n"+channels
                 +b"        with get_session() as s:\n"+nickname+loop
                 +b"                                     fetched_at=None, **c))\n"
                 +b"    return await execute()\n\ndef history():\n    if True:\n"+history
                 +b"\n\ndef register(client_key,kept):\n"+stream+b"        kept.pop(0)\n")
        compile(fixture,"v013-fixture","exec")
        sha=bootstrap.blob_sha(fixture)
        for ending in (b"\n",b"\r\n"):
            with self.subTest(ending=ending), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                target=root/"app/api/messages.py"
                target.parent.mkdir(parents=True)
                target.write_bytes(fixture.replace(b"\n",ending))
                with patch("bootstrap.DM_SCOPE_ORIGINAL_SHA",sha):
                    self.assertEqual(repair_v013_scope(root),"already_fixed")
                    self.assertEqual(repair_v013_channels(root),"applied")
                    self.assertEqual(repair_v013_history(root),"applied")
                    self.assertEqual(bootstrap.repair_dm_nickname(root),"applied")
                    self.assertEqual(bootstrap.repair_dm_stream_limit(root),"applied")
                    self.assertEqual(bootstrap.repair_dm_stream_limit(root),"already_fixed")
                    fixed=target.read_bytes()
                    self.assertEqual(canonical_current_dm(fixed),fixture)
                    self.assertIn(b"mediahub_channels: bool = False",fixed)
                    self.assertIn(b'platform == "shipinhao" and mediahub_channels',fixed)
                    self.assertEqual(repair_v013_channels(root),"already_fixed")
                    target.write_bytes(fixed+b"# unrelated edit"+ending)
                    self.assertEqual(repair_v013_channels(root),"skipped_unrecognized_source")
