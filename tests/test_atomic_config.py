import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mediahub.backup import BackupSchedule
from mediahub.maintenance_handoff import atomic


class AtomicConfigTest(unittest.TestCase):
    def test_failed_serialization_or_sync_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"settings.json"
            atomic(path,{"enabled":True})
            original=path.read_bytes()
            with self.assertRaises(TypeError):
                atomic(path,{"unsupported":object()})
            self.assertEqual(path.read_bytes(),original)
            self.assertEqual(list(path.parent.iterdir()),[path])
            with patch("mediahub.maintenance_handoff.os.fsync",side_effect=OSError("disk error")):
                with self.assertRaises(OSError):
                    atomic(path,{"enabled":False})
            self.assertEqual(path.read_bytes(),original)
            self.assertEqual(list(path.parent.iterdir()),[path])

    def test_backup_schedule_recovers_non_object_and_uses_atomic_write(self):
        with tempfile.TemporaryDirectory() as directory:
            schedule=BackupSchedule(Path(directory))
            schedule.path.write_text("[]",encoding="utf-8")
            self.assertEqual(schedule.read(),{"enabled":False,"last":0.0})
            schedule.set_enabled(True)
            self.assertEqual(json.loads(schedule.path.read_text(encoding="utf-8")),
                             {"enabled":True,"last":0.0})
            self.assertEqual(list(Path(directory).iterdir()),[schedule.path])
