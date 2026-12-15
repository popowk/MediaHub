"""Repeatable synthetic performance smoke benchmark; no platform data or network."""
from datetime import datetime,timedelta,timezone
from pathlib import Path
import json
import sqlite3
import tempfile
import time
import tracemalloc
from mediahub.metrics import Store
from mediahub.report import build_comparison
from mediahub.upstream import sync

def main():
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        source=root/"source.db"
        destination=root/"metrics.db"
        db=sqlite3.connect(source)
        db.execute("CREATE TABLE accountwork(platform TEXT,account_id INTEGER,item_id TEXT,fetched_at TEXT,play_count INTEGER,like_count INTEGER,comment_count INTEGER,share_count INTEGER,collect_count INTEGER)")
        base=datetime(2026,12,1,tzinfo=timezone.utc)
        count=2000
        db.executemany("INSERT INTO accountwork VALUES(?,?,?,?,?,?,?,?,?)",
                       (("douyin" if i%2 else "xhs",i%40+1,str(i),base.isoformat(),100,10,2,1,1) for i in range(count)))
        db.commit()
        elapsed=[]
        tracemalloc.start()
        for day in range(3):
            db.execute("UPDATE accountwork SET fetched_at=?,play_count=100+?*20,like_count=10+?*2",((base+timedelta(days=day)).isoformat(),day,day))
            db.commit()
            start=time.perf_counter()
            assert sync(source,destination)["processed"]==count
            elapsed.append(round(time.perf_counter()-start,3))
        start=time.perf_counter()
        assert sync(source,destination)["processed"]==count
        repeated=round(time.perf_counter()-start,3)
        store=Store(destination)
        start=time.perf_counter()
        result=build_comparison(store,base+timedelta(days=1),base+timedelta(days=2),mode="previous")
        report_time=round(time.perf_counter()-start,3)
        assert result["work_count"]==count
        assert result["comparison"]["totals"]["plays"]["matched"]==count//2
        assert result["totals"]["plays"]["delta"]==count//2*20
        assert result["totals"]["reads"]["delta"] is None
        assert result["totals"]["impressions"]["delta"] is None
        start=time.perf_counter()
        filtered=build_comparison(store,base+timedelta(days=1),base+timedelta(days=2),platform="douyin",account="2")
        filtered_time=round(time.perf_counter()-start,3)
        assert filtered["work_count"]==50
        _,peak=tracemalloc.get_traced_memory()
        tracemalloc.stop()
        db.close()
        print(json.dumps({"fixture_works":count,"accounts":40,"snapshot_periods":3,"observation_rows":count//2*3*9,
                          "import_seconds":elapsed,"repeat_import_seconds":repeated,
                          "comparison_seconds":report_time,"filtered_report_seconds":filtered_time,
                          "python_traced_peak_mib":round(peak/1024**2,2)},indent=2))

def interaction_stress():
    """Synthetic multi-account ingestion, replay, retention and restart checks."""
    from contextlib import closing
    from unittest.mock import Mock
    from mediahub.interaction_probe import InteractionProbe, save_observation
    from mediahub import webhook_gate
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/"notifications.db"
        probe=InteractionProbe(path)
        probe.configure(True)
        with closing(sqlite3.connect(path)) as db,db:
            db.execute("PRAGMA journal_mode=WAL")
        now=int(time.time())
        accounts=3
        per_account=2500
        def batch(account,start):
            return [(f"{account}-{i}","likes",now-per_account+i,"synthetic","点赞","","","","")
                    for i in range(start,start+500)]
        tracemalloc.start()
        begin=time.perf_counter()
        for account in range(1,accounts+1):
            for start in range(0,per_account,500):
                assert save_observation(path,"xhs",account,"likes",200,"messageList",500,batch(account,start))
        ingest=time.perf_counter()-begin
        assert probe.tick(Mock()) is True
        with closing(sqlite3.connect(path)) as db:
            retained=db.execute("SELECT account_id,COUNT(*) FROM interaction_event GROUP BY account_id ORDER BY account_id").fetchall()
            assert retained==[(account,2000) for account in range(1,accounts+1)],retained
            revision=db.execute("SELECT revision FROM interaction_revision WHERE id=1").fetchone()[0]
        begin=time.perf_counter()
        for _ in range(10):
            for account in range(1,accounts+1):
                assert save_observation(path,"xhs",account,"likes",200,"messageList",500,batch(account,per_account-500))
        replay=time.perf_counter()-begin
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT revision FROM interaction_revision WHERE id=1").fetchone()[0]==revision
            assert db.execute("SELECT COUNT(*) FROM interaction_event").fetchone()[0]==accounts*2000
        begin=time.perf_counter()
        for _ in range(100):
            probe.next_tick=0
            assert not probe.tick(Mock())
        idle=time.perf_counter()-begin
        target={"url":"https://example.invalid/synthetic-token"}
        other={"url":"https://example.invalid/other-token"}
        with closing(sqlite3.connect(path)) as db,db:
            webhook_gate.defer(db,target,now+3600)
            db.execute("UPDATE interaction_event SET event_time=? WHERE event_id='1-500'",(now-31*86400,))
        restored=InteractionProbe(path)
        with webhook_gate.reserve(path,target) as allowed:
            assert not allowed
        with webhook_gate.reserve(path,other) as allowed:
            assert allowed
        restored.maintain()
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT COUNT(*) FROM interaction_event").fetchone()[0]==accounts*2000-1
            assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        _,peak=tracemalloc.get_traced_memory()
        tracemalloc.stop()
        print(json.dumps({"interaction_accounts":accounts,"unique_input_rows":accounts*per_account,
                          "duplicate_replayed_rows":10*accounts*500,"retained_before_expiry":accounts*2000,
                          "idle_checks":100,"ingest_seconds":round(ingest,3),
                          "duplicate_replay_seconds":round(replay,3),"idle_check_seconds":round(idle,3),
                          "python_traced_peak_mib":round(peak/1024**2,2),
                          "database_bytes":path.stat().st_size,"integrity":"ok"},indent=2))


if __name__=="__main__":
    main()
    interaction_stress()
