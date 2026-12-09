"""Regression for the pinned upstream private-message closure repair."""
import asyncio
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bootstrap import repair_dm_scope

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
