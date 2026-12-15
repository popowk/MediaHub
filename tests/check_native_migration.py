"""Run the two exact upstream SQLite schemas in separate processes."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from mediahub import catalog
from mediahub.upstream import sync
import bootstrap
from mediahub.xhs_stats_patch import transform as transform_stats
from mediahub.xhs_realtime_patch import transform_monitor
from mediahub.douyin_realtime_patch import transform as transform_douyin

INIT = """
import sys
from datetime import datetime
from app.db import init_db, get_session
from app.models import DouyinAccount, AccountWork, DmConversation, DmMessage
from sqlmodel import select

init_db(sys.argv[1])
with get_session() as db:
    if sys.argv[2] == "seed":
        account = DouyinAccount(platform="xhs", nickname="migration-fixture", cookie="synthetic")
        db.add(account)
        db.commit()
        db.refresh(account)
        aid = account.id
        db.add(AccountWork(platform="xhs", account_id=aid, item_id="fixture-work",
                           desc="fixture", play_count=120, like_count=8,
                           fetched_at=datetime(2026, 1, 1)))
        db.add(DmConversation(platform="xhs", account_id=aid, conv_id="fixture-conv",
                               unread_count=2, peer_uid="fixture-peer"))
        db.add(DmMessage(platform="xhs", account_id=aid, conv_id="fixture-conv",
                          msg_id="fixture-message", direction="in", text="synthetic"))
        db.commit()
    else:
        account = db.exec(select(DouyinAccount).where(DouyinAccount.nickname=="migration-fixture")).one()
        assert account.cookie=="synthetic"
        work = db.exec(select(AccountWork).where(AccountWork.account_id==account.id)).one()
        assert work.item_id=="fixture-work" and work.play_count==120 and work.like_count==8
        conv = db.exec(select(DmConversation).where(DmConversation.account_id==account.id)).one()
        assert conv.unread_count==2 and conv.conv_id=="fixture-conv"
        message = db.exec(select(DmMessage).where(DmMessage.account_id==account.id)).one()
        assert message.msg_id=="fixture-message" and message.text=="synthetic"
"""

def run_schema(root, db, mode):
    subprocess.run([sys.executable, "-c", INIT, str(db), mode],
                   cwd=root.resolve(), check=True, timeout=90)

def check_previous_patches(old):
    # Actual previous upstream blobs, both pristine and locally repaired.
    files={"app/api/messages.py","app/engine/monitor.py","app/engine/im_receiver.py",*bootstrap.PREVIOUS_STATS_SHA}
    for relative in files:
        raw=(old/relative).read_bytes()
        assert bootstrap.migration_patch_status(relative,raw),relative
        if relative=="app/api/messages.py":
            patched=raw.replace(bootstrap.DM_SCOPE_OLD,bootstrap.DM_SCOPE_NEW,1)
            assert patched!=raw,relative
        elif relative=="app/engine/monitor.py":
            patched,status=transform_monitor(raw,expected=bootstrap.PREVIOUS_MONITOR_SHA)
            assert status=="applied",relative
        elif relative=="app/engine/im_receiver.py":
            patched,status=transform_douyin(raw,expected=bootstrap.PREVIOUS_DOUYIN_SHA)
            assert status=="applied",relative
        else:
            patched,status=transform_stats(relative,raw,expected=bootstrap.PREVIOUS_STATS_SHA[relative])
            assert status=="applied",relative
        assert bootstrap.migration_patch_status(relative,patched),relative
        assert not bootstrap.migration_patch_status(relative,patched+b"\n# unknown local edit\n"),relative


def main(old, new):
    check_previous_patches(old)
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        db=root/"creatorhub.sqlite"
        run_schema(old,db,"seed")
        run_schema(new,db,"verify")
        run_schema(new,db,"verify")
        with closing(sqlite3.connect(db)) as con:
            assert con.execute("PRAGMA quick_check").fetchone()==("ok",)
            tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert {"workgrowthwatch","workmetricsnapshot","feedcollectiontask","feedwork","feeddiscovery"}<=tables,tables
            columns={r[1] for r in con.execute("PRAGMA table_info(douyinaccount)")}
            assert {"login_revision","xhs_creator_expired"}<=columns,columns
        accounts=catalog.accounts(db,"xhs")
        assert len(accounts)==1 and accounts[0]["nickname"]=="migration-fixture"
        works=catalog.works(db,platform="xhs")
        assert len(works)==1 and works[0]["play_count"]==120
        assert sync(db,root/"metrics.sqlite")["processed"]==1
    print("Actual CreatorHub old-to-new SQLite migration and MediaHub catalog verified")

if __name__=="__main__":
    main(Path(sys.argv[1]),Path(sys.argv[2]))
