"""Channels reservations must not enter published work totals or local reports."""
import asyncio
from contextlib import closing
from datetime import datetime,timezone
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from mediahub.channels_publication import normalize, read_labels
from mediahub import local_report,metrics,report,upstream,work_labels

NOW=1798500000
COVER="https://finder.video.qq.com/c?encfilekey=unique-cover-key-001"
WORK=dict(item_id="export/123",create_time=NOW-1000,play_count=0)


class ChannelsPublicationTest(unittest.TestCase):
    def test_schedule_beats_upload_and_requires_publication(self):
        for fields in ({"publishStatus":"预约待发布","scheduledTime":(NOW+60)*1000},
                       {"desc":{"schedule_time":NOW+60}},{"publishTime":NOW+60}):
            item=normalize(fields,WORK,now=NOW)
            self.assertEqual((item["status"],item["create_time"]),("scheduled",NOW+60))
            self.assertEqual(metrics.publication_state(item["create_time"],item["status"],now=NOW+600),"scheduled")
        self.assertEqual(normalize({"isScheduled":True},WORK,now=NOW)["create_time"],0)
        self.assertEqual(normalize({"scheduledTime":NOW-1},WORK,now=NOW)["status"],"publication_unknown")
        self.assertEqual(normalize({"postStatus":"已取消预约"},WORK,now=NOW)["status"],"cancelled")
        self.assertEqual(normalize({"publishState":"已发布","publishTime":NOW-10},WORK,now=NOW)["create_time"],NOW-10)
        self.assertEqual(normalize({"description":"预约待发布"},WORK,now=NOW)["status"],"publication_unknown")
        self.assertEqual(normalize({"statusText":"已发布"},WORK,now=NOW)["status"],"published")

    def test_channels_effective_time_is_not_upload_or_proof_of_publication(self):
        raw=dict(status=1,handleStatus=2,createTime=WORK["create_time"],effectiveTime=NOW+60)
        for key,value in (("effectiveTime",NOW+60),("effective_time",str((NOW+60)*1000))):
            row=normalize({**dict(status=1,handleStatus=2),key:value},WORK,now=NOW)
            self.assertEqual((row["status"],row["create_time"]),("scheduled",NOW+60))
        self.assertEqual(normalize(raw,WORK,now=NOW+70)["status"],"publication_unknown")
        live=normalize(dict(raw,actualPublishTime=NOW+65),WORK,now=NOW+70)
        self.assertEqual((live["status"],live["create_time"]),("published",NOW+65))
        self.assertEqual(normalize(dict(raw,postStatus="已取消预约"),WORK,now=NOW)["status"],"cancelled")
        for item in (dict(status=1,handleStatus=2),dict(desc=dict(effectiveTime=NOW+60))):
            self.assertEqual(normalize(item,WORK,now=NOW)["status"],"publication_unknown")

    def test_live_analytics_with_no_views_requires_release_row(self):
        row=dict(status=1,createTime=NOW-1000,yesterdayReadCount=0,avgPlayTimeSec=0,
                 fastFlipRate=0.0,fullPlayRate=0)
        self.assertEqual(normalize(row,WORK,now=NOW),dict(WORK,status="published"))
        for extra in (dict(effectiveTime=NOW-60),dict(status=0),dict(isScheduled=True),
                      dict(createTime=NOW-1),dict(auditStatus="审核中"),dict(fastFlipRate=None),
                      dict(accepted=True,fullPlayRate=False),dict(scheduleTime=NOW+10)):
            self.assertNotEqual(normalize(dict(row,**extra),WORK,now=NOW)["status"],"published")

    def test_rendered_schedule_requires_unique_cover(self):
        frame=SimpleNamespace(url="https://channels.weixin.qq.com/platform/post/list",
            evaluate=AsyncMock(return_value=[["unique-cover-key-001","定时发布 2026年12月30日 19:00"]]))
        page=SimpleNamespace(url=frame.url,frames=[frame])
        raw=dict(coverUrl=COVER)
        asyncio.run(read_labels(page,[raw,dict(raw)]))
        self.assertNotIn("isScheduled",raw)
        asyncio.run(read_labels(page,[raw]))
        parsed=normalize(raw,WORK,now=NOW)
        self.assertEqual(parsed["status"],"scheduled")
        self.assertEqual(datetime.fromtimestamp(parsed["create_time"],timezone.utc).hour,11)

    def test_new_confirmed_id_replaces_appointment_even_before_first_play(self):
        from mediahub.channels_publication import overrides
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("""CREATE TABLE accountwork(platform,account_id,item_id,desc,cover_url,
                create_time,status,fetched_at,play_count,comment_count,like_count,share_count,collect_count)""")
            for item,timestamp,status,seen in [("old",1704067200,"scheduled","2023-12-31"),
                                                ("new",1704067203,"published","2024-01-02")]:
                db.execute("""INSERT INTO accountwork VALUES('shipinhao',1,?,'标题',?,?,?,?,0,0,0,0,0)""",
                           ("export/"+item,COVER,timestamp,status,seen))
            self.assertEqual(overrides(db),{("1","export/old"):"superseded"})
            db.execute("UPDATE accountwork SET status='publication_unknown' WHERE item_id='export/new'")
            self.assertNotIn(("1","export/old"),overrides(db))

    def test_scope_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/"up.db"
            store=metrics.Store(Path(tmp)/"metrics.db")
            with closing(sqlite3.connect(src)) as db,db:
                db.execute("""CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform,account_id,item_id,
                    desc,media_type,cover_url,create_time,like_count,comment_count,collect_count,share_count,
                    play_count,status,fetched_at)""")
                for n,(account,cover,plays,status) in enumerate([
                    (1,COVER,0,""),(1,COVER+"&v=2",7,"published"),(2,COVER,0,""),
                    (1,COVER+"x",0,"published"),(1,COVER+"y",0,"scheduled")],1):
                    db.execute("""INSERT INTO accountwork VALUES(?,'shipinhao',?,?,'同一标题','video',
                        ?,?,0,0,0,0,?,?,?)""",(n,account,"export/"+str(n),cover,1700000000+n,
                        plays,status,f"2024-01-0{n} 07:00:00"))
            upstream.sync(src,store.path)
            start=datetime(2023,11,1,tzinfo=timezone.utc)
            end=datetime(2024,2,1,tzinfo=timezone.utc)
            data=report.build_report(store,start,end)
            self.assertEqual((data["work_count"],data["scheduled_count"],data["unconfirmed_count"]),(2,1,1))
            states={r["item_id"]:r["publication_state"] for r in work_labels.WorkLabels(store).list_works(src)}
            self.assertEqual(states["export/1"],"superseded")
            self.assertEqual(states["export/3"],"unconfirmed")
            self.assertEqual(states["export/4"],"published")
            works=local_report.published(src,start,end,{("shipinhao","1"),("shipinhao","2")})
            self.assertEqual({r["item_id"] for r in works},{"export/2","export/4"})
