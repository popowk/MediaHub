"""Pinned CreatorHub bridge for explicitly requested own-work Douyin replies."""
import hmac
import os
import re

MARKER="mediahub_exact_reply"
TOKEN_ENV="MEDIAHUB_EXACT_REPLY_TOKEN"
TOKEN_HEADER="X-MediaHub-Reply-Token"
ROUTE="/api/mediahub/exact-comment-reply"


def numeric_id(value):
    return isinstance(value,str) and bool(re.fullmatch(r"[1-9][0-9]{0,31}",value))


def authorized(value):
    token=os.environ.get(TOKEN_ENV,"")
    return bool(re.fullmatch(r"[a-f0-9]{64}",token) and isinstance(value,str)
                and hmac.compare_digest(token,value))


def install(router):
    # Imports belong to the pinned upstream process; core tests do not need
    # to install CreatorHub's full dependencies.
    from fastapi import HTTPException,Request
    from pydantic import BaseModel
    from sqlmodel import select
    from app import runtime
    from app.db import get_session
    from app.models import AccountWork,CommentRecord,CommentTask,DouyinAccount
    from app.submissions import submit_once

    class ReplyIn(BaseModel):
        work_id: int
        comment_id: str
        content: str

    @router.post(ROUTE)
    async def exact_comment_reply(body: ReplyIn,request: Request):
        if not authorized(request.headers.get(TOKEN_HEADER,"")):
            raise HTTPException(403,"MediaHub local bridge only")
        if not re.fullmatch(r"[a-f0-9]{32}",request.headers.get("idempotency-key","")):
            raise HTTPException(422,"Missing exact reply submission ID")
        content=body.content.strip()
        if body.work_id<=0 or not numeric_id(body.comment_id) or not 1<=len(content)<=500:
            raise HTTPException(400,"Invalid exact comment reply")
        engine=runtime.engine
        if engine is None or not getattr(engine,"mediahub_exact_reply_supported",False):
            raise HTTPException(503,"Exact reply adapter unavailable")
        with get_session() as s:
            def create():
                if engine._douyin_write_mode()!="api":
                    raise HTTPException(409,"Exact reply requires configured Douyin API mode")
                work=s.get(AccountWork,body.work_id)
                if not work or work.platform!="douyin" or not numeric_id(work.item_id):
                    raise HTTPException(404,"Own Douyin work unavailable")
                acc=s.get(DouyinAccount,work.account_id)
                if not acc or acc.platform!="douyin" or acc.status!="active":
                    raise HTTPException(409,"Account unavailable")
                matches=s.exec(select(AccountWork.id).where(AccountWork.platform=="douyin",
                    AccountWork.item_id==work.item_id).limit(2)).all()
                if matches!=[work.id]:
                    raise HTTPException(409,"Ambiguous work ownership")
                comments=s.exec(select(CommentRecord.text,CommentRecord.user_nickname,
                    CommentRecord.user_sec_uid,CommentRecord.create_time,CommentRecord.reply_to).where(
                    CommentRecord.platform=="douyin",CommentRecord.watch_id==0,
                    CommentRecord.aweme_id==work.item_id,
                    CommentRecord.comment_id==body.comment_id).distinct().limit(2)).all()
                if len(comments)!=1 or not comments[0][3]:
                    raise HTTPException(409,"Comment identity not confirmed")
                # One explicit MediaHub submission per comment. Never create
                # a second task after timeout, restart or ambiguous result.
                prior=s.exec(select(CommentTask.id).where(CommentTask.platform=="douyin",
                    CommentTask.account_id==acc.id,CommentTask.aweme_id==work.item_id,
                    CommentTask.target_comment_id==body.comment_id,
                    CommentTask.content_source==MARKER).limit(1)).first()
                if prior is not None:
                    raise HTTPException(409,"Existing reply task; reconcile it before further sending")
                text,nick,_,_,_=comments[0]
                task=CommentTask(platform="douyin",account_id=acc.id,aweme_id=work.item_id,
                    target_comment_id=body.comment_id,target_nick=nick,target_text=text,
                    work_desc=work.desc,content=content,content_source=MARKER,status="pending")
                s.add(task)
                s.flush()
                return {"id":task.id,"work_id":work.id,"account_id":acc.id,"item_id":work.item_id,
                        "comment_id":body.comment_id,"created_at":task.created_at.isoformat()}
            receipt,created=submit_once(s,request=request,scope="mediahub-exact-comment",body=body,create=create)
        task_id=receipt["id"]
        if created:
            try:
                await engine.execute_comment_task(task_id,exact_manual=True)
            except Exception:
                # A platform request might already have completed.
                pass
        with get_session() as s:
            task=s.get(CommentTask,task_id)
            if (not task or task.content_source!=MARKER or task.platform!="douyin"
                    or task.account_id!=receipt["account_id"] or task.aweme_id!=receipt["item_id"]
                    or task.target_comment_id!=body.comment_id or task.content!=content
                    or task.created_at.isoformat()!=receipt.get("created_at")):
                raise HTTPException(409,"Original reply task cannot be verified")
            if created and (task.status!="done" or not numeric_id(task.result)):
                task.status="uncertain"
                task.scheduled_at=None
                task.error="未取得可核对的发送成功凭证，请在平台核对；禁止自动重发"
                s.add(task)
                s.commit()
                s.refresh(task)
            # Replayed pending/doing tasks are never executed by this endpoint.
            status="done" if task.status=="done" and numeric_id(task.result) else "uncertain"
            return {"task_id":task_id,"status":status,"reply_id":task.result if status=="done" else "",
                    "replayed":not created}
