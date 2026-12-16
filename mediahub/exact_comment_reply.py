"""Pinned CreatorHub bridge for explicitly requested own-work Douyin replies."""
import hashlib
import hmac
import json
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
                and re.fullmatch(r"[a-f0-9]{64}",value) and hmac.compare_digest(token,value))


def digest_value(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()


def reservation_key(item_id,comment_id):
    # Independent of the request ID, account row and reply content. This
    # reservation survives task deletion, account recreation and restarts.
    return digest_value(["mediahub-exact-target-v1",item_id,comment_id])


def target_snapshot(s,work_id,comment_id):
    from sqlmodel import select
    from app.models import AccountWork,CommentRecord,DouyinAccount
    work=s.get(AccountWork,work_id)
    if not work or work.platform!="douyin" or not numeric_id(work.item_id):
        return None
    acc=s.get(DouyinAccount,work.account_id)
    if not acc or acc.platform!="douyin" or acc.status!="active":
        return None
    matches=s.exec(select(AccountWork.id).where(AccountWork.platform=="douyin",
        AccountWork.item_id==work.item_id).limit(2)).all()
    if matches!=[work.id]:
        return None
    comments=s.exec(select(CommentRecord.text,CommentRecord.user_nickname,
        CommentRecord.user_sec_uid,CommentRecord.create_time,CommentRecord.reply_to).where(
        CommentRecord.platform=="douyin",CommentRecord.watch_id==0,
        CommentRecord.aweme_id==work.item_id,
        CommentRecord.comment_id==comment_id).distinct().limit(2)).all()
    if len(comments)!=1 or not comments[0][3]:
        return None
    return work,acc,comments[0]


def target_fingerprint(acc,comment):
    return digest_value([acc.id,acc.login_revision,acc.uid,acc.sec_uid,list(comment)])


def task_matches(task,receipt):
    return bool(task and task.content_source==MARKER and task.platform=="douyin"
        and task.id==receipt.get("id") and task.account_id==receipt.get("account_id")
        and task.aweme_id==receipt.get("item_id") and task.target_comment_id==receipt.get("comment_id")
        and digest_value(task.content)==receipt.get("content_hash")
        and task.created_at.isoformat()==receipt.get("created_at"))


def conflicting_task(s,item_id,comment_id,exclude_id=None):
    from sqlalchemy import or_
    from sqlmodel import select
    from app.models import CommentTask
    stmt=select(CommentTask.id).where(CommentTask.platform=="douyin",
        CommentTask.aweme_id==item_id,CommentTask.target_comment_id==comment_id,
        or_(CommentTask.content_source==MARKER,CommentTask.status.notin_(("failed","canceled"))))
    if exclude_id is not None:
        stmt=stmt.where(CommentTask.id!=exclude_id)
    return s.exec(stmt.limit(1)).first() is not None


def validate_exact_task(s,task,receipt):
    """Run inside the native account operation lock, before any write."""
    from app.models import TaskSubmission
    if not isinstance(receipt,dict) or not task_matches(task,receipt) or task.archived:
        return False
    claim=s.get(TaskSubmission,reservation_key(task.aweme_id,task.target_comment_id))
    if not claim or claim.scope!="mediahub-exact-target-v1":
        return False
    try:
        if json.loads(claim.response_json)!=receipt:
            return False
    except (ValueError,TypeError):
        return False
    snapshot=target_snapshot(s,receipt["work_id"],task.target_comment_id)
    if not snapshot:
        return False
    work,acc,comment=snapshot
    return (work.item_id==task.aweme_id and acc.id==task.account_id
            and target_fingerprint(acc,comment)==receipt.get("target_hash")
            and not conflicting_task(s,task.aweme_id,task.target_comment_id,task.id))


def install(router):
    # Imports belong to the pinned upstream process; core tests do not need
    # to install CreatorHub's full dependencies.
    from fastapi import HTTPException,Request
    from pydantic import BaseModel
    from app import runtime
    from app.db import get_session
    from app.models import CommentTask,TaskSubmission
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
                snapshot=target_snapshot(s,body.work_id,body.comment_id)
                if not snapshot:
                    raise HTTPException(409,"Own-work comment identity not confirmed")
                work,acc,comment=snapshot
                key=reservation_key(work.item_id,body.comment_id)
                # submit_once has already flushed its receipt in this same
                # transaction, serializing competing SQLite writers.
                if s.get(TaskSubmission,key) is not None or conflicting_task(s,work.item_id,body.comment_id):
                    raise HTTPException(409,"Existing reply reservation or task; reconcile before further sending")
                text,nick,_,_,_=comment
                task=CommentTask(platform="douyin",account_id=acc.id,aweme_id=work.item_id,
                    target_comment_id=body.comment_id,target_nick=nick,target_text=text,
                    work_desc=work.desc,content=content,content_source=MARKER,status="pending")
                s.add(task)
                s.flush()
                receipt={"id":task.id,"work_id":work.id,"account_id":acc.id,"item_id":work.item_id,
                    "comment_id":body.comment_id,"created_at":task.created_at.isoformat(),
                    "content_hash":digest_value(content),"target_hash":target_fingerprint(acc,comment)}
                s.add(TaskSubmission(digest=key,scope="mediahub-exact-target-v1",
                    payload_hash=receipt["content_hash"],response_json=json.dumps(receipt)))
                return receipt
            receipt,created=submit_once(s,request=request,scope="mediahub-exact-comment",body=body,create=create)
        task_id=receipt["id"]
        if created:
            try:
                await engine.execute_comment_task(task_id,exact_manual=True,exact_receipt=receipt)
            except Exception:
                # A platform request might already have completed.
                pass
        with get_session() as s:
            task=s.get(CommentTask,task_id)
            if not task_matches(task,receipt) or task.target_comment_id!=body.comment_id or task.content!=content:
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
