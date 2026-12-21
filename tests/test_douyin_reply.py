"""Offline exact conversation checks. No live account, browser or messages."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mediahub.douyin_reply import send_existing, matches_peer


class ExistingReply(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client=SimpleNamespace(send_dm=AsyncMock(return_value=(True,"")),last_error="",
                                    fetch_dm_conversations=AsyncMock())
        self.row={"conv_id":"selected","conv_short_id":"2","ticket":"fixture","peer_uid":"peer"}

    async def send(self,short="",ticket=""):
        return await send_existing(self.client,"selected",short,ticket,"peer","sec","test")

    async def test_no_profile_or_list_read_when_known(self):
        self.assertEqual(await self.send("2","fixture"),(True,""))
        self.client.fetch_dm_conversations.assert_not_awaited()
        self.client.send_dm.assert_awaited_once_with("selected","2","fixture","test")

    async def test_missing_details_refresh_only_same_thread(self):
        self.client.fetch_dm_conversations.return_value=[dict(self.row,conv_id="other"),self.row]
        self.assertEqual(await self.send(),(True,""))
        self.client.fetch_dm_conversations.assert_awaited_once()
        self.client.send_dm.assert_awaited_once_with("selected","2","fixture","test")

    async def test_conflict_or_group_never_sends(self):
        self.assertFalse(matches_peer({"peer_uid":"peer","peer_sec_uid":"other"},"peer","sec"))
        for rows in ([],[dict(self.row,conv_id="other")],[self.row,self.row],
                     [dict(self.row,peer_uid="other")],[dict(self.row,conv_type=2)],
                     [dict(self.row,ticket="")],[dict(self.row,conv_short_id="3")]):
            self.client.fetch_dm_conversations.return_value=rows
            self.assertFalse((await self.send("2"))[0])
        self.client.send_dm.assert_not_awaited()

    async def test_timeout_uncertain_no_retry(self):
        self.client.send_dm.side_effect=TimeoutError("sensitive")
        result=await self.send("2","fixture")
        self.assertFalse(result[0])
        self.assertTrue(result[1].startswith("write_uncertain:"))
        self.assertNotIn("sensitive",result[1])
        self.client.send_dm.assert_awaited_once()
