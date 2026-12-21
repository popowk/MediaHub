"""Apply exact reply support only to the three verified CreatorHub v0.14.1 files."""
from .source_patch import source_file,transform_staged,replace_source

API="app/api/comment_rules.py"
RUNNER="app/engine/comment_task_runner.py"
SCHEDULER="app/engine/comment_rules_runner.py"
SCHEDULER_SHA="c660ce01c770cb5d960fdc21dbf5cf086529cae2"
SCHEDULER_EDITS=[
    ('tasks = s.exec(select(CommentTask).where(CommentTask.status == "pending")).all()', 'tasks = s.exec(select(CommentTask).where(CommentTask.status == "pending", CommentTask.content_source != "mediahub_exact_reply")).all()'),
    ('            if t.status not in ("draft", "pending", "failed"):\n                return {"ok": False, "error": f"任务状态为 {t.status}，不可重写"}',
     '            if t.content_source=="mediahub_exact_reply":\n                return {"ok":False,"error":"精确回复内容不可重写"}\n            if t.status not in ("draft", "pending", "failed"):\n                return {"ok": False, "error": f"任务状态为 {t.status}，不可重写"}')
]
API_SHA="f7f116993f8edbd983fa08d2d9653224e8ed2ff1"
RUNNER_SHA="995f7ad8ee5e8ed86b09766b23ff757b50eaa451"

API_EDITS=[
    ("router = APIRouter()","router = APIRouter()\nfrom mediahub.exact_comment_reply import install as install_exact_reply\ninstall_exact_reply(router)"),
    ('        if t.status not in ("draft", "pending", "failed"):\n            raise HTTPException(400, f"任务状态为 {t.status},不可编辑")',
     '        if t.content_source=="mediahub_exact_reply":\n            raise HTTPException(409,"精确回复内容不可编辑")\n        if t.status not in ("draft", "pending", "failed"):\n            raise HTTPException(400, f"任务状态为 {t.status},不可编辑")')
]

RUNNER_EDITS=[
    ("class CommentTaskRunnerMixin:",
     "class CommentTaskRunnerMixin:\n    mediahub_exact_reply_supported=True"),
    ("async def execute_comment_task(self, task_id: int, *, scheduled: bool = False) -> dict:",
     "async def execute_comment_task(self, task_id: int, *, scheduled: bool = False, exact_manual: bool = False, exact_receipt: dict | None = None) -> dict:"),
    ("                account_id = t.account_id if t else None\n            if await has_active_open_browser(account_id):",
     """                account_id = t.account_id if t else None
                exact = bool(t and t.content_source=="mediahub_exact_reply")
                if exact and (scheduled or not exact_manual):
                    return {"ok":False,"error":"精确回复只允许 MediaHub 主动提交"}
                if exact_manual:
                    from mediahub.exact_comment_reply import task_matches
                    if not exact or not isinstance(exact_receipt,dict) or not task_matches(t,exact_receipt):
                        return {"ok":False,"error":"精确回复提交身份已变化"}
            if await has_active_open_browser(account_id):"""),
    ("return await self._execute_comment_task_locked(task_id)",
     "return await self._execute_comment_task_locked(task_id, exact_manual=exact_manual, exact_receipt=exact_receipt)"),
    ("async def _execute_comment_task_locked(self, task_id: int) -> dict:",
     "async def _execute_comment_task_locked(self, task_id: int, *, exact_manual: bool = False, exact_receipt: dict | None = None) -> dict:"),
    ("            deferred = self._task_deferral(t)", """            exact = t.content_source=="mediahub_exact_reply"
            if exact or exact_manual:
                from mediahub.exact_comment_reply import validate_exact_task
                if not exact or not exact_manual or not validate_exact_task(s,t,exact_receipt):
                    return {"ok":False,"error":"精确回复目标、账号或提交凭证已变化"}
            deferred = self._task_deferral(t)"""),
    ("            bili_write_mode = (",
     """            exact = t.content_source=="mediahub_exact_reply"
            if exact or exact_manual:
                from mediahub.exact_comment_reply import platform_id
                api_ready = ((platform=="douyin" and dy_write_mode=="api") or
                    (platform=="xhs" and self._xhs_comment_write_mode()=="api" and xsec_token
                     and acc.identity_mode!="native" and not acc.xhs_read_expired
                     and (acc.browser_backend or "").strip().lower()!="adspower"))
                if (not exact or not exact_manual or not api_ready
                        or acc.platform!=platform or acc.status!="active"
                        or not platform_id(platform,aweme_id) or not platform_id(platform,target_cid)):
                    return {"ok":False,"error":"精确回复目标或 API 通道不可用"}
            bili_write_mode = ("""),
    ('        manual_only = platform == "xhs" and xhs_mode == "manual"',
     """        if exact and platform=="xhs" and xhs_mode!="api":
            return {"ok":False,"error":"小红书 API 通道已变化"}
        manual_only = platform == "xhs" and xhs_mode == "manual"\n"""),
    ("        uncertain = uncertain or (\n            not ok and str(err or \"\").startswith(\"write_uncertain:\"))",
     """        if exact:
            from mediahub.exact_comment_reply import platform_id
            if ok and not platform_id(platform,result):
                ok=False
                uncertain=True
                err="精确回复未取得明确的评论 ID，请人工核对"
        uncertain = uncertain or (
            not ok and str(err or "").startswith("write_uncertain:"))""")
]

def transform(raw,path):
    sha,edits={API:(API_SHA,API_EDITS),RUNNER:(RUNNER_SHA,RUNNER_EDITS),SCHEDULER:(SCHEDULER_SHA,SCHEDULER_EDITS)}[path]
    return transform_staged(raw,sha,(edits,),path)

def repair(source):
    # Validate all three source files before enabling the adapter. The route also
    # checks runner capability, so a partial write cannot enable sending.
    prepared=[]
    for path in (SCHEDULER,RUNNER,API):
        target=source_file(source,path)
        if target is None:
            return "skipped_missing_or_unsafe"
        raw=target.read_bytes()
        changed,status=transform(raw,path)
        if status not in ("applied","already_fixed"):
            return status
        if changed is not None:
            prepared.append((target,raw,changed))
    for target,raw,changed in prepared:
        status=replace_source(target,raw,changed)
        if status!="applied":
            return status
    return "applied" if prepared else "already_fixed"
