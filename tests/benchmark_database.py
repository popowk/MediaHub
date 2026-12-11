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

if __name__=="__main__":
    main()
