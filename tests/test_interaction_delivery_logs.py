import json
import tempfile
import unittest
from pathlib import Path

from mediahub.logs import Logs


class InteractionDeliveryLogsTest(unittest.TestCase):
    def test_interaction_task_and_related_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            incident = "a123456789ab"
            other = "b123456789ab"
            entries = [
                ("ERROR", "failure", {"incident": incident}),
                ("INFO", "detail", {"task": "interaction_delivery", "incident": incident}),
                ("ERROR", "failure", {"incident": other}),
                ("INFO", "detail", {"task": "dm_delivery", "incident": other}),
                ("INFO", "interaction detail", {"schema_kind": "unknown"}),
            ]
            (directory / "workbench.log").write_text(
                "".join("2026-12-15 12:00:00 " + level + " " + marker + " " + json.dumps(payload) + "\n"
                        for level, marker, payload in entries),
                encoding="utf-8",
            )
            rows = Logs(directory).read(mode="detail", task="interaction_delivery")
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(incident in line for line in rows))
            self.assertTrue(any(" ERROR failure " in line for line in rows))
            self.assertFalse(any(other in line for line in rows))
            with self.assertRaises(ValueError):
                Logs(directory).read(mode="normal", task="interaction_delivery")


    def test_interaction_filter_includes_http_details_but_normal_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            rows=[
                ("detail",{"task":"interaction_collect","interaction_phase":"open"}),
                ("interaction detail",{"schema_kind":"count_shape"}),  # Legacy shape record without a task key.
                ("detail",{"task":"interaction_collect","interaction_phase":"page"}),
                ("detail",{"task":"interaction_collect","interaction_phase":"persist"}),
                ("detail",{"task":"interaction_delivery","state":"sent"}),
            ]
            lines=["2026-12-17 09:20:00 INFO "+marker+" "+json.dumps(payload) for marker,payload in rows]
            (directory/"workbench.log").write_text("\n".join(lines),encoding="utf-8")
            logs=Logs(directory)
            self.assertEqual(logs.read(mode="detail",task="interaction_collect"),list(reversed(lines[:4])))
            self.assertEqual(logs.read(mode="detail",task="interaction_delivery"),lines[4:])
            self.assertEqual(logs.read(mode="normal"),[])
