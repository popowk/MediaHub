import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

from mediahub.message_display import display_message
from mediahub.dm_queue import dm_message,message_identity
from mediahub import inbox

RAW=json.dumps({"subType":"greeting","image":"https://fe-video-qc.xhscdn.com/example.png","emojiKey":"[谢谢宝R]"},ensure_ascii=False)


class MessageDisplayTest(unittest.TestCase):
    def test_recognized_emoji_and_normal_text(self):
        self.assertEqual(display_message("xhs",RAW),"[谢谢宝R]")
        for raw in ("你好","[谢谢宝R]",'{"emojiKey":"[谢谢宝R]"}','{"hello":"world"}','{broken'):
            self.assertEqual(display_message("xhs",raw),raw)
        self.assertEqual(display_message("douyin",RAW),RAW)
        self.assertIsNone(display_message("xhs",None))

    def test_existing_history_and_webhook_are_formatted_without_mutating_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            with closing(sqlite3.connect(source)) as db,db:
                db.executescript("""
                    CREATE TABLE douyinaccount(id INTEGER PRIMARY KEY,platform TEXT,nickname TEXT,alias TEXT,group_name TEXT,status TEXT,account_role TEXT,follower_count INTEGER,aweme_count INTEGER);
                    INSERT INTO douyinaccount VALUES(1,'xhs','shop','','','active','hybrid',0,0);
                    CREATE TABLE dmconversation(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,peer_nickname TEXT,peer_uid TEXT,peer_sec_uid TEXT,last_text TEXT,last_time INTEGER,unread_count INTEGER);
                    CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,direction TEXT,text TEXT,msg_type TEXT,create_time INTEGER);
                """)
                db.execute("INSERT INTO dmconversation VALUES(1,'xhs',1,'c','customer','uid','',?,1700000000,1)",(RAW,))
                db.execute("INSERT INTO dmmessage VALUES(1,'xhs',1,'c','m','in',?,'text',1700000000)",(RAW,))
            self.assertEqual(inbox.conversations(source,1)[0]["last_text"],"[谢谢宝R]")
            self.assertEqual(inbox.aggregate_conversations(source)[0]["last_text"],"[谢谢宝R]")
            self.assertEqual(inbox.messages(source,1,"c")[ "messages"][0]["text"],"[谢谢宝R]")
            event=message_identity({"platform":"xhs","account_id":1,"conv_id":"c","msg_id":"m"})
            with patch("mediahub.dm_queue.account_display",return_value="shop"):
                body=dm_message(source,{"platform":"xhs","account":"1","source_id":1,"event_time":1700000000,"event_id":event})
            self.assertIn("[谢谢宝R]",body)
            self.assertNotIn("emojiKey",body)
            self.assertNotIn("https://",body)
            with closing(sqlite3.connect(source)) as db,db:
                self.assertEqual(db.execute("SELECT text FROM dmmessage").fetchone()[0],RAW)
                db.execute("DELETE FROM dmconversation")
            self.assertEqual(inbox.archived_conversations(source,None,"")[0]["last_text"],"[谢谢宝R]")
