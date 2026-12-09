from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mediahub.history import History, markdown_bytes
from mediahub.metrics import Store
from mediahub.report import build_report
from mediahub.settings import ModelSettings


class HistorySettingsTest(unittest.TestCase):
    def test_history_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "metrics.db")
            a = datetime(2026,12,1,tzinfo=timezone.utc)
            b = datetime(2026,12,2,tzinfo=timezone.utc)
            store.observe("douyin","secret-account","secret-item",a,{"plays":10},"test")
            store.observe("douyin","secret-account","secret-item",b,{"plays":20},"test")
            history = History(root / "reports.db")
            record = history.save(build_report(store,a,b),"test-model","运营报告")
            reopened = History(root / "reports.db")
            self.assertEqual(reopened.list()[0]["id"], record["id"])
            saved = reopened.get(record["id"])
            self.assertEqual(saved["evidence"]["totals"]["plays"]["delta"], 10)
            self.assertNotIn("secret-account", str(saved))
            self.assertIn("运营报告", markdown_bytes(saved).decode())
            self.assertTrue(reopened.delete(record["id"]))
            self.assertIsNone(reopened.get(record["id"]))

    def test_settings_do_not_persist_key(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {}, clear=True):
            path = Path(tmp) / "model.json"
            settings = ModelSettings(path)
            config = settings.update({"base_url":"http://127.0.0.1:8080/v1",
                                      "model":"test","api_key":"private-token"})
            self.assertTrue(config["has_key"])
            self.assertNotIn("private-token", path.read_text(encoding="utf-8"))
            self.assertFalse(ModelSettings(path).public()["has_key"])
            self.assertTrue(settings.update({"base_url":"http://127.0.0.1:8080/v1","model":"other"})["has_key"])
            self.assertFalse(settings.update({"base_url":"https://example.com/v1","model":"other"})["has_key"])
            with self.assertRaises(ValueError):
                settings.update({"base_url":"http://example.com/v1","model":"x"})
