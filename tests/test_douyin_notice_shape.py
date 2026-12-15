import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

from mediahub.interaction_probe import InteractionProbe, douyin_shape, clean_douyin_shape, save_observation


class DouyinNoticeShapeTest(unittest.TestCase):
    def test_only_known_field_names_and_types_survive(self):
        payload={"status_code":0,"notice_list_v2":[
            {"nid":"private-id","type":999,"comment_notice":{"comment":{
                "text":"private-body","cid":"private-comment","unknown-private-key":"secret"},
                "from_user":{"nickname":"private-name","uid":"private-user"}}}]}
        shape=douyin_shape(payload)
        self.assertEqual(shape["nid"],["string"])
        self.assertEqual(shape["type"],["integer"])
        self.assertEqual(shape["comment_notice"],["object"])
        self.assertEqual(shape["text"],["string"])
        self.assertEqual(shape["comment_notice.comment.text"],["string"])
        self.assertEqual(shape["comment_notice.from_user.uid"],["string"])
        array=douyin_shape({"notice_list_v2":[{"digg_notice":{"user":[
            {"nickname":"private-name","uid":123},{"uid":"private-id"},
            {"content":"uninspected"}]}}]})
        self.assertEqual(array["digg_notice.user[].uid"],["integer","string"])
        self.assertNotIn("digg_notice.user[].content",array)
        self.assertNotIn("private",json.dumps(array))
        self.assertEqual(clean_douyin_shape({"comment_notice.private.text":["string"],
            "user[].uid":["integer"],"user.uid":["private-value"]}),{"user[].uid":["integer"]})
        self.assertEqual(douyin_shape({"notice_list_v2":[{"comment":{"comment":{"comment":{
            "comment":{"text":"outside-depth"}}}}}]}).get("text"),None)
        self.assertNotIn("private",json.dumps(shape))
        self.assertEqual(douyin_shape({"status_code":5,**{"notice_list_v2":payload["notice_list_v2"]}}),{})
        self.assertEqual(douyin_shape({"notice_list_v2":[]}),{})
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            logger=Mock()
            save_observation(path,"douyin",5,"notifications",200,"notice_list_v2",1,shape=shape)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_shape").fetchone()[0],0)
            probe.configure(True)
            shape["private-key"]=["string"]
            shape["nickname"]=["private-value"]
            save_observation(path,"douyin",5,"notifications",200,"notice_list_v2",1,shape=shape)
            probe.tick(logger)
            report=json.loads(logger.info.call_args.args[1])
            self.assertIn("row_shape",report)
            self.assertNotIn("private",json.dumps(report))
            self.assertEqual(report["row_shape"]["nid"],["string"])
            self.assertEqual(report["row_shape"]["comment_notice.comment.text"],["string"])
            save_observation(path,"douyin",5,"notifications",200,"notice_list_v2",1,shape={"nid":["integer"]})
            probe.next_tick=0
            probe.tick(logger)
            self.assertEqual(json.loads(logger.info.call_args.args[1])["row_shape"],{"nid":["integer"]})
            save_observation(path,"douyin",5,"notifications",200,"invalid",None)
            probe.next_tick=0
            probe.tick(logger)
            self.assertNotIn("row_shape",json.loads(logger.info.call_args.args[1]))
