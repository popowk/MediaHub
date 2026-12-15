import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mediahub import webhook_gate
from mediahub.dm_queue import DMQueue
from mediahub.comment_notifications import CommentNotifications
from mediahub.interaction_probe import InteractionProbe


class WebhookGateTest(unittest.TestCase):
    def test_shared_reservation_and_persistent_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            dm=DMQueue(path)
            comments=CommentNotifications(path)
            interaction=InteractionProbe(path)
            target={"url":"https://example.invalid/private-token"}
            alias={**target,"name":"another alias"}
            other={"url":"https://example.invalid/other-token"}
            now=int(time.time())
            with patch("mediahub.webhook_gate.time.time",return_value=now):
                with webhook_gate.reserve(dm.path,target) as allowed:
                    self.assertTrue(allowed)
                    with webhook_gate.reserve(comments.path,alias) as allowed2:
                        self.assertFalse(allowed2)
                    with webhook_gate.reserve(interaction.path,other) as allowed3:
                        self.assertTrue(allowed3)
                    with closing(sqlite3.connect(path)) as db,db:
                        webhook_gate.defer(db,target,now+90)
                with webhook_gate.reserve(comments.path,alias) as allowed:
                    self.assertFalse(allowed)
                with webhook_gate.reserve(interaction.path,other) as allowed:
                    self.assertTrue(allowed)
            # Recreate worker, cooldown must survive process restart.
            dm=DMQueue(path)
            with patch("mediahub.webhook_gate.time.time",return_value=now+89):
                with webhook_gate.reserve(dm.path,target) as allowed:
                    self.assertFalse(allowed)
            with patch("mediahub.webhook_gate.time.time",return_value=now+90):
                with webhook_gate.reserve(dm.path,target) as allowed:
                    self.assertTrue(allowed)
            with closing(sqlite3.connect(path)) as db:
                self.assertNotIn("private-token",str(db.execute("SELECT * FROM webhook_endpoint_pause").fetchall()))

    def test_exception_releases_reservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"db"
            DMQueue(path)
            target={"url":"https://example.invalid/private-token"}
            with self.assertRaises(RuntimeError):
                with webhook_gate.reserve(path,target) as allowed:
                    self.assertTrue(allowed)
                    raise RuntimeError("simulated send failure")
            with webhook_gate.reserve(path,target) as allowed:
                self.assertTrue(allowed)
