"""Run the bridge against pinned native models and receipts, with a fake sender."""
import os
import sys
import tempfile
import types
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi import APIRouter,FastAPI
from fastapi.testclient import TestClient
from sqlmodel import SQLModel,Session,create_engine,select

from mediahub.exact_comment_reply import install,ROUTE,TOKEN_ENV,TOKEN_HEADER,MARKER,authorized,validate_exact_task,reservation_key

sys.path.insert(0,str(Path(sys.argv[1]).resolve()))
import app
from app.models import AccountWork,CommentRecord,CommentTask,DouyinAccount,TaskSubmission

with tempfile.TemporaryDirectory() as tmp:
    db=create_engine("sqlite:///"+str(Path(tmp)/"native.sqlite"),connect_args={"check_same_thread":False})
    SQLModel.metadata.create_all(db,tables=[m.__table__ for m in (AccountWork,CommentRecord,CommentTask,DouyinAccount,TaskSubmission)])
    @contextmanager
    def get_session():
        with Session(db) as session:
            yield session
    db_module=types.ModuleType("app.db")
    db_module.get_session=get_session
    runtime=types.ModuleType("app.runtime")
    class Engine:
        mediahub_exact_reply_supported=True
        mode="api"
        calls=[]
        result="98765"
        mutate=None
        sent=[]
        def _xhs_comment_write_mode(self):
            return self.mode
        def _douyin_write_mode(self):
            return self.mode
        async def execute_comment_task(self,task_id,*,exact_manual=False,exact_receipt=None):
            assert exact_manual
            self.calls.append(task_id)
            if self.mutate:
                self.mutate()
            with get_session() as s:
                task=s.get(CommentTask,task_id)
                assert task.content_source==MARKER and task.status=="pending"
                if not validate_exact_task(s,task,exact_receipt):
                    return {"ok":False}
                assert not validate_exact_task(s,task,{**exact_receipt,"account_id":999})
                self.sent.append(task_id)
                task.status="done"
                task.result=self.result
                s.add(task)
                s.commit()
    engine=Engine()
    runtime.engine=engine
    with get_session() as s:
        s.add(DouyinAccount(id=1,platform="douyin",status="active"))
        s.add(AccountWork(id=1,platform="douyin",account_id=1,item_id="12345"))
        s.add(DouyinAccount(id=2,platform="xhs",status="active",identity_mode="legacy"))
        s.add(AccountWork(id=2,platform="xhs",account_id=2,item_id="a"*24,xsec_token="fixture"))
        s.add(CommentRecord(platform="xhs",watch_id=0,aweme_id="a"*24,
                            comment_id="b"*24,text="fixture",create_time=1234))
        for cid in ("23456","34567","45678","56789","67890"):
            s.add(CommentRecord(platform="douyin",watch_id=0,aweme_id="12345",
                                comment_id=cid,text="fixture",create_time=1234))
        s.commit()
    with patch.dict(sys.modules,{"app.db":db_module,"app.runtime":runtime}),patch.object(app,"runtime",runtime,create=True),patch.dict(os.environ,{TOKEN_ENV:"a"*64}):
        assert not authorized("é"*64)
        router=APIRouter()
        install(router)
        api=FastAPI()
        api.include_router(router)
        with TestClient(api) as client:
            payload={"work_id":1,"comment_id":"23456","content":"reply"}
            headers={TOKEN_HEADER:"a"*64,"Idempotency-Key":"b"*32}
            assert client.post(ROUTE,json=payload).status_code==403
            engine.mode="hybrid"
            assert client.post(ROUTE,json=payload,headers=headers).status_code==409
            assert not engine.calls
            engine.mode="api"
            first=client.post(ROUTE,json=payload,headers=headers)
            assert first.status_code==200,first.text
            assert first.json()["status"]=="done",first.text
            assert len(engine.calls)==1
            replay=client.post(ROUTE,json=payload,headers=headers)
            assert replay.json()["replayed"] and len(engine.calls)==1
            assert client.post(ROUTE,json={**payload,"content":"different"},headers=headers).status_code==409
            assert client.post(ROUTE,json=payload,headers={**headers,"Idempotency-Key":"c"*32}).status_code==409
            assert len(engine.calls)==1
            # Physical deletion and a fresh request key cannot bypass reservation.
            with get_session() as s:
                assert s.get(TaskSubmission,reservation_key("12345","23456"))
                s.delete(s.get(CommentTask,engine.calls[0]))
                s.commit()
            assert client.post(ROUTE,json=payload,headers={**headers,"Idempotency-Key":"1"*32}).status_code==409
            assert client.post(ROUTE,json=payload,headers=headers).status_code==409
            assert len(engine.calls)==1
            engine.result="ok"
            uncertain=client.post(ROUTE,json={**payload,"comment_id":"34567"},headers={**headers,"Idempotency-Key":"d"*32})
            assert uncertain.json()["status"]=="uncertain",uncertain.text
            assert len(engine.calls)==2
            assert client.post(ROUTE,json={**payload,"comment_id":"34567"},headers={**headers,"Idempotency-Key":"e"*32}).status_code==409
            with get_session() as s:
                task=s.get(CommentTask,engine.calls[-1])
                assert task.status=="uncertain" and task.content_source==MARKER
            engine.result="98765"
            # Simulate a relogin while the explicit send waits for its account lock.
            def relogin():
                with get_session() as s:
                    acc=s.get(DouyinAccount,1)
                    acc.login_revision+=1
                    s.add(acc)
                    s.commit()
            engine.mutate=relogin
            blocked=client.post(ROUTE,json={**payload,"comment_id":"45678"},headers={**headers,"Idempotency-Key":"f"*32})
            assert blocked.json()["status"]=="uncertain",blocked.text
            assert len(engine.calls)==3 and len(engine.sent)==2
            engine.mutate=None
            # Ordinary native queued replies also block a new exact reply.
            with get_session() as s:
                s.add(CommentTask(platform="douyin",account_id=1,aweme_id="12345",
                                  target_comment_id="56789",content="native",status="pending"))
                s.commit()
            assert client.post(ROUTE,json={**payload,"comment_id":"56789"},headers={**headers,"Idempotency-Key":"2"*32}).status_code==409
            with get_session() as s:
                account=s.get(DouyinAccount,1)
                account.status="invalid"
                s.add(account)
                s.commit()
            assert client.post(ROUTE,json={**payload,"comment_id":"67890"},headers={**headers,"Idempotency-Key":"3"*32}).status_code==409
            assert len(engine.calls)==3 and len(engine.sent)==2
            xhs={"work_id":2,"comment_id":"b"*24,"content":"reply"}
            xheaders={**headers,"Idempotency-Key":"4"*32}
            engine.mode="browser"
            assert client.post(ROUTE,json=xhs,headers=xheaders).status_code==409
            engine.mode="api"
            engine.result="c"*24
            sent=client.post(ROUTE,json=xhs,headers=xheaders)
            assert sent.json()["status"]=="done",sent.text
            assert client.post(ROUTE,json=xhs,headers=xheaders).json()["replayed"]
            assert len(engine.sent)==3
            with get_session() as s:
                task=s.get(CommentTask,engine.sent[-1])
                assert task.platform=="xhs" and task.xsec_token=="fixture"
    db.dispose()
print("Exact reply bridge: token, API mode, own-work identity, durable receipts and ambiguous result verified")
