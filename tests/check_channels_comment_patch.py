from pathlib import Path
import sys
import os
from mediahub.channels_comment_patch import PATH,SHA,EDITS,transform,open_scoped_entry,open_scoped_entry_when_ready,open_management_work,MANAGEMENT_ROUTE
from mediahub.channels_comment_patch import CommentCapture, DIRECT_ROUTE_EDITS, SECOND_RENDER_EDITS, ENTRY_EDITS, ENTRY_RESULT_EDITS, MANAGEMENT_EDITS, RENDER_EDITS, repair
from mediahub.source_patch import blob_sha, transform_staged
from tempfile import TemporaryDirectory
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

def check_channel_metadata():
    cp=CommentCapture("work")
    endpoint="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/comment/list?objectId=work"
    row=dict(commentId="root",content="示例",commentTime="2024-01-01 08:00:01",authorContact=dict(nickName="甲"),
             replyList=[dict(commentId="reply",commentTimestamp="1704067202000",commentUserInfo={"nickname":"乙"}),
                        dict(commentId="anonymous",content="单独评论")])
    cp.ingest(endpoint,201,None,{"errCode":0,"data":{"commentList":[row,
        dict(commentId="unknown",content="时间未知",updateTime=1704067201,commentTime="昨天",replyContact={"nickName":"其他"}),
        dict(commentId="mixed",username="A",authorContact=dict(username="B",nickName="不同用户")),
        dict(commentId="conflict",commentTime=1704067201,createTimeMs=1704067202000,
             nickName="甲",authorContact=dict(nickName="乙"))]}})
    assert cp.rows["root"]["createtime"]==1704067201 and cp.rows["root"]["nickname"]=="甲"
    assert "createtime" not in row and "nickname" not in row
    reply,anonymous=cp.rows["root"]["replyList"]
    assert reply["createtime"]==1704067202 and reply["nickname"]=="乙"
    for missing in (cp.rows["unknown"],cp.rows["conflict"],cp.rows["mixed"],anonymous):
        assert "createtime" not in missing and "nickname" not in missing
    summary=cp.summary()
    assert summary["timedRows"]==summary["namedRows"]==1 and "示例" not in str(summary)


    from mediahub.channels_comment_patch import _comment_fields,fill_channel_metadata
    for value in ("2024年1月1日 8:00","2024/1/1 08:00","2024.1.1 08:00:00",
                  1704067200.0,"1704067200.000","1704067200000000","2024-01-01T00:00Z",{"seconds":"1704067200","nanos":1}):
        assert _comment_fields(dict(comment_create_time=value))["createtime"]==1704067200,value
    for value in ("2024年1月1日","2024-01-01T08:00","2024-01/01 8:00",True,9999999999,"昨日 13:15"):
        assert "createtime" not in _comment_fields(dict(createtime=value)),value
    assert not _comment_fields(dict(createtime=1704067201,createTime=1704067202))
    assert _comment_fields(dict(createtime=1704067201,commentTimeStr="2024/1/1 08:00"))["createtime"]==1704067201
    assert "createtime" not in _comment_fields(dict(createtime=1704067201,commentTimeStr="2024/1/1 08:01"))
    assert set(summary["timeShapes"])=={"commenttime_text","no_field","other_time_field","conflict"}
    observed=dict(comment_id="cid",text="同一条",user_nickname="甲",reply_to="",user_sec_uid="one",create_time=1704067201)
    original=dict(observed,platform="shipinhao",watch_id=0,user_nickname="",create_time=0)
    for change in (dict(watch_id=1),dict(platform="other"),dict(comment_id="other"),dict(text="other"),
                   dict(user_sec_uid="two"),dict(user_nickname="乙"),dict(reply_to="parent"),dict(create_time=1704067202)):
        existing=SimpleNamespace(**dict(original,**change))
        assert not fill_channel_metadata(existing,observed) and vars(existing)==dict(original,**change)
    existing=SimpleNamespace(**original)
    assert fill_channel_metadata(existing,observed) and not fill_channel_metadata(existing,observed)
    assert (existing.user_nickname,existing.create_time)==("甲",1704067201)


check_channel_metadata()


def check_reply_delta():
    from mediahub.channels_comment_patch import fresh_channel_rows
    capture=CommentCapture("work")
    endpoint="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/comment/list?objectId=work"
    def ingest(**fields):
        capture.ingest(endpoint,201,None,dict(errCode=0,data=dict(commentList=[dict(commentId="root",content="根",**fields)])))
    ingest(replyList=[dict(commentId="one",content="一")],sub_comments=[
        dict(commentId="two",content="二"),dict(commentId="wrong",objectId="other"),
        dict(commentId="other",rootCommentId="unrelated")])
    ingest(level_two_comment=[dict(commentId="three",content="三")])
    assert {r["commentId"] for r in fresh_channel_rows(capture.rows,{"root"})}=={"one","two","three"}
    assert capture.summary()["replyRows"]==3 and capture.summary()["listShapes"]=={"rows":2}
    assert len(capture.rows["root"]["levelTwoComment"])==3
    ingest(replyList=[dict(commentId="three",content="冲突")])
    assert {r["commentId"] for r in fresh_channel_rows(capture.rows,{"root"})}=={"one","two"}
    known={"root","other","old"}
    for key in ("levelTwoComment","replyList","subComments","children"):
        child={"commentId":"new","content":"新增","children":[{"id":"unverified"}]}
        raw={"root":{"commentId":"root",key:[{"commentId":"old"},child,dict(child),
            {"id":"cross","rootCommentId":"other"},{"id":"self","replyCommentId":"self"},
            {"commentId":"left","id":"right"},{"commentId":"wrong","parent_comment_id":"other"}]}}
        assert fresh_channel_rows(raw,known)==[{"commentId":"new","content":"新增","rootCommentId":"root"}]
        assert not fresh_channel_rows(raw,known|{"new"})
        assert "rootCommentId" not in child and child["children"]
        assert not fresh_channel_rows({**raw,"other":{"commentId":"other",key:[child]}},known)
        new={"commentId":"first",key:[child]}
        assert fresh_channel_rows({**raw,"first":new},known)==[new]
        assert fresh_channel_rows(raw,set())==list(raw.values())


def check_scoped_empty_alias():
    endpoint="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/comment/list?objectId=work"
    row=dict(objectId="work",commentId="first",content="fixture")
    def capture(rows,url=endpoint,**extra):
        probe=CommentCapture("work")
        probe.ingest(url,201,None,dict(errCode=0,data=dict(commentInfo=[],commentList=rows,**extra)))
        return probe
    probe=capture([row])
    assert probe.verified==1 and set(probe.rows)=={"first"}
    assert probe.summary()["listSources"]=={"assistant_list_scoped_alias":1}
    assert probe.summary()["nativeWorkCount"] is None
    probe.index_posts(201,{"errCode":0,"data":{"list":[{"objectId":"work","commentCount":3}]}})
    assert probe.summary()["nativeWorkCount"]==3
    for failed in (capture([dict(row,objectId="other")]),capture([{"commentId":"first"}]),
                   capture([dict(row,id="second")]),capture([dict(row,rootCommentId="other")]),
                   capture([row],comments=[dict(row,commentId="second")]),
                   capture([row],endpoint.replace("/comment/list?","/comment/other?")),
                   capture([row],endpoint.replace("=work","=other"))):
        assert not failed.verified and not failed.rows and failed.error()
    assert capture([]).verified==1


check_scoped_empty_alias()
check_reply_delta()

raw=(Path(sys.argv[1])/PATH).read_bytes()
fixed,status=transform(raw)
assert status=="applied",status
compile(fixed,PATH,"exec")
assert transform(fixed)==(None,"already_fixed")
assert transform(raw.replace(b"\n",b"\r\n"))==(fixed.replace(b"\n",b"\r\n"),"applied")
assert transform(raw+b"\n# local change\n")== (None,"skipped_unrecognized_source")
assert b"capture.ingest(resp.url, resp.status, body, payload)" in fixed
assert b"Do not click an unscoped first comment button" in fixed
assert b"for route in (MANAGEMENT_ROUTE, COMMENT_MGMT_URL, *POST_LIST_URLS):" in fixed
print("Channels native comment response scope, idempotence and syntax verified")

previous,previous_status=transform_staged(raw,SHA,(EDITS,),PATH)
assert previous_status=="applied"
assert transform(previous)==(fixed,"applied")
assert b"capture.record_entry(await open_comment_work_when_ready(" in fixed
assert b"page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator,capture))" in fixed

# #132 (063a5ea) and #142 (eea527b) had identical on-disk output.
# Pin its git blob independently, not just a substring/reversed edit.
early,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS),PATH)
legacy=early.replace(b"open_scoped_entry_when_ready",b"open_scoped_entry")
assert blob_sha(legacy)== "d5f4960b239dd99bc3f00b16140fae2f58ecf9b3"
prior,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS),PATH)
released704,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS),PATH)
released706,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS),PATH)
released730,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS),PATH)
released731,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS),PATH)
from mediahub.channels_comment_patch import EVIDENCE_EDITS
released745,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS),PATH)
from mediahub.channels_comment_patch import POST_RENDER_EDITS
released756,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS,POST_RENDER_EDITS),PATH)
from mediahub.channels_comment_patch import POST_PAGE_EDITS, POST_PROGRESS_EDITS, POST_SIDEBAR_EDITS, POST_MENU_EDITS, POST_WAIT_EDITS, PAGER_EDITS, mount_post_sidebar, on_post_list, step_work_pager
released764,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS,POST_RENDER_EDITS,POST_PAGE_EDITS),PATH)
released_previous,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS,POST_RENDER_EDITS,POST_PAGE_EDITS,POST_PROGRESS_EDITS),PATH)
released_sidebar,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS,POST_RENDER_EDITS,POST_PAGE_EDITS,POST_PROGRESS_EDITS,POST_SIDEBAR_EDITS),PATH)
released_menu,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS,POST_RENDER_EDITS,POST_PAGE_EDITS,POST_PROGRESS_EDITS,POST_SIDEBAR_EDITS,POST_MENU_EDITS),PATH)
released_wait,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS,POST_RENDER_EDITS,POST_PAGE_EDITS,POST_PROGRESS_EDITS,POST_SIDEBAR_EDITS,POST_MENU_EDITS,POST_WAIT_EDITS),PATH)
released783,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS,POST_RENDER_EDITS,POST_PAGE_EDITS,POST_PROGRESS_EDITS,POST_SIDEBAR_EDITS,POST_MENU_EDITS,POST_WAIT_EDITS,PAGER_EDITS),PATH)
from mediahub.channels_comment_patch import INDEXED_PAGE_EDITS
released784,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS,POST_RENDER_EDITS,POST_PAGE_EDITS,POST_PROGRESS_EDITS,POST_SIDEBAR_EDITS,POST_MENU_EDITS,POST_WAIT_EDITS,PAGER_EDITS,INDEXED_PAGE_EDITS),PATH)
from mediahub.channels_comment_patch import RESPONSE_STATUS_EDITS
released831,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS,POST_RENDER_EDITS,POST_PAGE_EDITS,POST_PROGRESS_EDITS,POST_SIDEBAR_EDITS,POST_MENU_EDITS,POST_WAIT_EDITS,PAGER_EDITS,INDEXED_PAGE_EDITS,RESPONSE_STATUS_EDITS),PATH)
from mediahub.channels_comment_patch import DEEP_INDEX_EDITS
released834,_=transform_staged(raw,SHA,(EDITS,ENTRY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS,POST_RENDER_EDITS,POST_PAGE_EDITS,POST_PROGRESS_EDITS,POST_SIDEBAR_EDITS,POST_MENU_EDITS,POST_WAIT_EDITS,PAGER_EDITS,INDEXED_PAGE_EDITS,RESPONSE_STATUS_EDITS,DEEP_INDEX_EDITS),PATH)
for source in (released834,released831,released784,released783,released_wait,released_menu,released_sidebar,released_previous,released764,legacy,early,prior,released704,released706,released730,released731,released745,released756):
    assert transform(source)==(fixed,"applied")
    assert transform(source.replace(b"\n",b"\r\n"))==(fixed.replace(b"\n",b"\r\n"),"applied")
with TemporaryDirectory() as directory:
    target=Path(directory)/PATH
    target.parent.mkdir(parents=True)
    for modified in (legacy+b"\n# local fix\n",legacy.replace(b"open_scoped_entry",b"open_scoped_entry_when_ready",1)):
        target.write_bytes(modified)
        assert repair(directory)=="skipped_unrecognized_source"
        assert target.read_bytes()==modified
    target.write_bytes(legacy)
    assert repair(directory)=="applied"
    assert target.read_bytes()==fixed
    assert repair(directory)=="already_fixed"

PAGER_CASES=("pager_next","pager_wrong","pager_return","pager_virtual","pager_no_return","pager_micro","pager_weui","pager_deep","pager_shallow")


def native_pager_fixture(case):
    return """<script>
    const pagerCase=CASE_VALUE;
    const f=document.createElement('iframe');
    f.style='height:250px;width:700px';
    f.onload=()=>{
      const w=f.contentWindow;
      const root=f.contentDocument.querySelector('wujie-app').attachShadow({mode:'open'});
      root.innerHTML='<main class="post-list"><h1>动态管理</h1><div id="works"></div><mp-pagination></mp-pagination></main>';
      const cards=root.querySelector('#works');
      const pager=root.querySelector('mp-pagination').attachShadow({mode:'open'});
      pager.innerHTML='<div class="weui-desktop-pagination"><button type="button" id="prev">上一页</button><span>1 / 3</span><button type="button" id="next">下一页</button></div>';
      const previous=pager.querySelector('#prev'),next=pager.querySelector('#next');
      previous.disabled=true;
      const deep=pagerCase==='pager_deep'||pagerCase==='pager_shallow';
      const weui=pagerCase==='pager_weui'||deep;
      if(weui){
        for(const btn of [previous,next]){
          btn.textContent='';
          btn.className='weui-desktop-icon-btn';
          btn.style='width:25px;height:25px';
        }
      }
      const work='local-test-work';
      function targetCard(){
        cards.innerHTML='<div class="post-item" data-object-id="'+work+'"><button>评论管理</button></div>';
        const owner=pagerCase==='pager_wrong'?'other-work':work;
        cards.querySelector('button').onclick=()=>w.fetch('/cgi-bin/mmfinderassistant-bin/comment/list?objectId='+owner);
      }
      if(pagerCase==='pager_return')cards.innerHTML='<div class="post-item" data-object-id="'+work+'">缓存里的目标作品</div>';
      async function move(n){
        pager.querySelector('span').textContent=n+(weui?' / 11':' / 3');
        previous.disabled=n===1;
        const prefix=pagerCase==='pager_micro'||weui?'/micro/content':'';
        await w.fetch(prefix+'/cgi-bin/mmfinderassistant-bin/post/post_list?page='+n).then(r=>r.json());
        if((pagerCase==='pager_micro' && n<3) || (weui && n<(deep?11:4))){
          cards.innerHTML='<div class="post-item" data-object-id="old-'+n+'">其他作品</div>';
          return;
        }
        if((pagerCase==='pager_return' || pagerCase==='pager_no_return') && n===2){
          cards.innerHTML='<div class="post-item" data-object-id="other-work">其他作品</div>';
        }else if(pagerCase==='pager_virtual' && n===2){
          cards.innerHTML='<div class="post-item" data-object-id="other-work" style="margin-top:240vh">其他作品</div>';
          w.addEventListener('scroll',targetCard,{once:true});
        }else targetCard();
      }
      next.onclick=()=>move(pagerCase==='pager_micro'||weui?parseInt(pager.querySelector('span').textContent,10)+1:2);
      if(pagerCase==='pager_micro'||weui)move(1);
      previous.onclick=()=>move(1);
    };
    f.srcdoc='<wujie-app></wujie-app>';
    document.body.append(f);
    </script>""".replace("CASE_VALUE",repr(case))


async def reject_unsafe_work_pagers(page):
    route="https://channels.weixin.qq.com/platform/post/list"
    await page.goto(route)
    head='<span>1 / 3</span>'
    btn='<button type="button">下一页</button>'
    def wrap(content):
        return '<mp-pagination>'+content+'</mp-pagination>'
    for markup in (
        wrap(head+btn+btn),wrap('<span>3 / 3</span>'+btn),wrap('<span>1 / 2</span>'+head+btn),
        wrap(head+'<form>'+btn+'</form>'),wrap(head+'<button disabled>下一页</button>'),
        wrap(head+'<a role="button" href="/platform/publish">下一页</a>'),
        wrap(head+'<button aria-label="删除">下一页</button>'),wrap(head+'<button>›</button>'),
        wrap(head+btn)+wrap(head+btn),'<section><h2>评论</h2>'+wrap(head+btn)+'</section>',
    ):
        await page.set_content('<main class="post-list">'+markup+'</main>')
        probe=CommentCapture("A")
        probe.enter_route(route)
        probe.record_entry("unscoped")
        assert await step_work_pager(page,route,probe,set()) is None,markup
    for right in ('<button class="weui-desktop-icon-btn" title="删除"></button>',
                  '<button class="weui-desktop-icon-btn" data-action="delete"></button>',
                  '<button class="weui-desktop-icon-btn" disabled></button>'):
        await page.set_content('<main class="post-list">'+wrap(
            '<button disabled class="weui-desktop-icon-btn"></button>'+head+right)+'</main>')
        probe=CommentCapture("A")
        probe.enter_route(route)
        probe.record_entry("unscoped")
        probe.index_posts(201,{"errCode":0,"data":{"list":[{"exportId":"other"}]}})
        probe.route_receipts=1
        assert probe.route_indexed and not probe.indexed_target() and not probe.entry_aliases()
        assert await step_work_pager(page,route,probe,set()) is None,right
    # An indexed WeUI card and a sibling pager can be inside plain
    # containers. Explicit nav labels and the disabled first arrow matter.
    async def indexed_step(content):
        await page.set_content('<div><div class="weui-desktop-list__item">作品</div>'+wrap(content)+'</div>')
        probe=CommentCapture("A")
        probe.enter_route(route)
        probe.record_entry("unscoped")
        probe.index_posts(201,{"errCode":0,"data":{"list":[{"exportId":"other"}]}})
        probe.route_receipts=1
        return await step_work_pager(page,route,probe,set()),probe.pager_results
    nav='<span class="weui-desktop-pagination__nav" title="下一页" style="display:inline-block;width:25px;height:25px"></span>'
    parts='<span>1</span><span>／</span><span>3</span>'
    for body in (head+nav,'1 / 8'+nav,head.replace("1 / 3","第 1 页 / 共 3 页")+nav,parts+nav):
        step,states=await indexed_step(body)
        assert step and step[1]==1 and states["advanced"]==1,states
    field='<span><input aria-label="当前页" value="1"> / 3</span>'
    for html in (field+nav,parts+nav+'<span>跳至</span><input><span>页</span>'):
        step,states=await indexed_step(html)
        assert step and step[1:3]==(1,3),states
    step,states=await indexed_step(field.replace("当前页","跳转页")+nav)
    assert step is None and states.get("input")==1,states
    arrows='<button disabled class="weui-desktop-icon-btn"></button>'+parts+'<button class="weui-desktop-icon-btn"></button>'
    step,states=await indexed_step(arrows)
    assert step and step[1]==1 and states.get("split")==1,states
    # Shared navigation wrappers surround a pair, not a single target.
    icon='<svg width="12" height="12"></svg>'
    steps=('<span class="weui-desktop-pagination__nav"><button disabled>'+icon+
           '</button>'+head+'<button id="go">'+icon+'</button></span>')
    for body in (steps,steps.replace(head,field),steps.replace(head,parts),
                 head+'<button><i style="display:block;width:16px;height:16px" title="下页"></i></button>'):
        step,states=await indexed_step(body)
        assert step and step[1:3]==(1,3),(body,states)
    for body in (steps.replace(" disabled",""),steps.replace('id="go"','id="delete"'),
                 steps.replace('id="go"','data-page="3"'),steps.replace('id="go"','data-action="send"'),
                 steps.replace('id="go"','aria-label="上一页"'),steps.replace('id="go"','disabled'),
                 steps.replace('id="go"','data-tooltip="关闭评论"'),steps.replace("<svg ","<svg data-action='send' "),
                 steps.replace(head,head+head),steps+btn.replace("下一页","提交"),
                 head+'<button title="删除"><span title="下一页">›</span></button>'):
        step,states=await indexed_step(body)
        assert step is None and not states.get("advanced"),(body,states)
    for body in (arrows.replace(" disabled",""),parts+parts+nav,
                 head+nav.replace('下一页','删除'),head+nav.replace('<span','<span data-action="send"'),
                 head+nav+nav,nav,head+nav.replace('下一页','上一页')):
        step,states=await indexed_step(body)
        assert step is None and not states.get("advanced"),states
    await page.set_content('<main class="post-list">'+wrap(head+btn)+'</main>')
    class ListRequest:
        url="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/post/post_list"
    # Numeric pagers need independently verified native pagination.
    # Retain no request or response, reject partial/contradictory pages.
    async def numbered(indicator,request_body='{"currentPage":1,"pageSize":2}',total=5,control=btn):
        await page.set_content('<main class="post-list">'+wrap(indicator+control)+'</main>')
        p=CommentCapture("A")
        p.enter_route(route)
        p.record_entry("unscoped")
        request=ListRequest()
        p.post_requested(request)
        result=p.ingest(request.url,201,request_body,{"errCode":0,"data":{"totalCount":total,
                         "list":[{"objectId":"B"},{"objectId":"C"}]}})
        p.response_read(request,result)
        return await step_work_pager(page,route,p,set()),p
    active='<span aria-current="page">1</span>'
    step,p=await numbered(active)
    assert step and step[1:3]==(1,3) and p.pager_results.get("indexed")==1,p.pager_results
    p.enter_route(route)
    assert p.route_page is None
    step,p=await numbered("")
    assert step and step[1:3]==(1,3) and p.pager_results.get("native")==1,p.pager_results
    # The first list has been read, but the native pager mounts late.
    # A new receipt, a changed target or duplicate controls stop the read.
    for change in ("mounted","target","receipt","ambiguous","restricted","absent"):
        await page.set_content('<main class="post-list"></main>')
        p=CommentCapture("A")
        p.enter_route(route)
        p.record_entry("unscoped")
        request=ListRequest()
        p.post_requested(request)
        value=p.ingest(request.url,201,'{"currentPage":1,"pageSize":2}',{"errCode":0,
                       "data":{"totalCount":5,"list":[{"objectId":"B"},{"objectId":"C"}]}})
        p.response_read(request,value)
        delays=[]
        async def mount(delay):
            delays.append(delay)
            if change=="absent":
                return
            if change=="target":
                p.route_target=True
            elif change=="receipt":
                p.route_receipts+=1
            elif change=="restricted":
                p.hard_error="risk_http"
            await page.locator("main").evaluate("(e,html)=>e.innerHTML=html",
                                                wrap(btn)*(2 if change=="ambiguous" else 1))
        with patch.object(page,"wait_for_timeout",side_effect=mount):
            step=await step_work_pager(page,route,p,set())
        assert bool(step)==(change=="mounted"),(change,p.pager_results)
        assert len(delays)==(4 if change=="absent" else 1),change
        assert p.pager_results.get("render_recovered",0)==int(change=="mounted")
        assert p.page_advances==int(change=="mounted")
    previous='<span class="pagination-prev disabled">‹</span>'
    forward='<span class="pagination-next" style="cursor:pointer">›</span>'
    for control,ok in ((previous+forward,True),('<div style="cursor:pointer">下一页</div>',True),
                       (forward,False),(previous+forward+forward,False),
                       (previous+forward.replace("›","删除"),False),
                       (previous+forward.replace("<span ","<span data-page='3' "),False),
                       (previous+forward.replace("<span ","<span data-action='send' "),False)):
        step,p=await numbered('<input value="1">',control=control)
        assert bool(step)==ok,(control,p.pager_results)
    inert='<a href="javascript:void(0);" style="cursor:pointer">下一页</a>'
    pages='<span class="current">1</span>'+inert.replace('下一页','2')
    arrows=('<a href="javascript:;" class="disabled"><i class="weui-desktop-icon_arrow-left">‹</i></a>'+
            inert.replace("下一页",'<i class="weui-desktop-icon_arrow-right">›</i>'))
    for control,ok in ((inert,True),(inert.replace("javascript:void(0);","#"),True),
                       (pages,True),(arrows,True),(arrows.replace("disabled",""),False),
                       (pages.replace("current","other"),False),(pages.replace(">2<",">3<"),False),
                       (inert+inert,False),(inert.replace("下一页","上一页"),False),
                       (inert.replace("void(0);","void(0);alert(1)"),False),
                       (inert.replace("javascript:void(0);","/platform/publish"),False),
                       (inert.replace("<a ","<a target='_blank' "),False),
                       (inert.replace("<a ","<a onclick='return false' "),False)):
        step,p=await numbered('<input value="1">',control=control)
        assert bool(step)==ok,(control,p.pager_results)
    for args in (("",None),("<span>第3页</span>",),(active.replace(">1",">2"),),(active,None),(active,'{"currentPage":1,"pageSize":20}'),
                 (active,'{"currentPage":1,"pageSize":2}',2),(active+head.replace("3","5"),)):
        step,p=await numbered(*args)
        assert step is None and not p.pager_results.get("advanced"),args
    probe=CommentCapture("A")
    probe.enter_route(route)
    req=ListRequest()
    probe.post_requested(req)
    outcome=probe.ingest(req.url,201,None,{"errCode":0,"data":{"list":[{"objectId":"A"}]}})
    probe.response_read(req,outcome)
    assert probe.route_target
    late=ListRequest()
    probe.post_requested(late)
    probe.enter_route("https://channels.weixin.qq.com/platform/post/finderNewLifePostList")
    probe.response_read(late,outcome)
    assert not probe.route_target and probe.indexed_target()
    probe.post_requested(req)
    probe.response_read(req,probe.ingest(req.url,201,None,{"errCode":0,"data":{"list":[{"objectId":"B"}]}}))
    assert probe.route_indexed and not probe.route_target
    for state in ("pending","seen","restricted","overflow","verified"):
        probe=CommentCapture("A")
        probe.enter_route(route)
        probe.record_entry("unscoped")
        if state=="pending": probe._post_pending[object()]=route
        if state=="seen": probe.index_posts(200,{"data":{"list":[]}})
        if state=="restricted": probe.hard_error="risk_http"
        if state=="overflow": probe.overflow=True
        if state=="verified": probe.verified=1
        assert await step_work_pager(page,route,probe,set()) is None,state


async def exercise_patched_entry(browser,source,*,expect_rows,appear_after=1,direct=False,late_post=False,late_index=""):
    from contextlib import suppress
    import logging
    direct_route="https://channels.weixin.qq.com/platform/comment"
    imports={"COMMENT_MGMT_URL":direct_route,"asyncio":asyncio,"suppress":suppress,"_log":logging.getLogger(__name__),
             "_is_login_url":lambda _:False,"_is_target_closed_error":lambda _:False,
             "POST_LIST_URLS":("https://channels.weixin.qq.com/platform/post/list",)}
    page=await browser.new_page()
    obj="local-test-work"
    body="""<meta charset="utf-8"><main id="list"></main><script>
      function loaded(){
        document.querySelector('#list').innerHTML='<ul><li data-object-id="local-test-work">评论管理</li></ul>';
        const li=document.querySelector('#list li');
        li.onclick=()=>fetch('/cgi-bin/mmfinderassistant-bin/comment/list?objectId=local-test-work')
      }
    </script>"""
    sidebar_cases=("sidebar","sidebar_menu","sidebar_hash","sidebar_expand","sidebar_wrong")
    calls=[]; scrolls=[]; clicks=[]
    wait_ticks=0
    delayed_cases=("wait_list","wait_pending","wait_sidebar","wait_comment","wait_wrong","deadline","interrupted_list")
    release_response=asyncio.Event()
    async def route(req):
        calls.append(req.request.url)
        if '/cgi-bin/mmfinderassistant-bin/post/post_list' in req.request.url:
            if late_post=="interrupted_list" and sum("/post/post_list" in u for u in calls)==1:
                await req.abort("connectionreset")
                return
            if late_post=="wait_pending":
                await release_response.wait()
            older=("?first" in req.request.url or (late_post in ("pager_return","pager_no_return") and "?page=2" in req.request.url))
            owner="older" if older else obj
            if late_post=="pager_micro" and req.request.url.endswith(("?page=1","?page=2")):
                owner="old-"+req.request.url[-1]
            if late_post in ("pager_weui","pager_deep","pager_shallow"):
                number=int(req.request.url.split("?page=")[1])
                works=[{"exportId":f"p-{number}-{i}"} for i in range(20)]
                if number==(4 if late_post=="pager_weui" else 11):
                    works[4]={"exportId":obj}
                await req.fulfill(status=201,json={"errCode":0,"data":{"list":works}})
            elif late_index=="created":
                await req.fulfill(status=201,json={"errCode":0,"data":{"list":[{"exportId":owner}]}})
            else:
                await req.fulfill(json={"data":{"list":[{"objectId":owner}]}})
        elif '/cgi-bin/mmfinderassistant-bin/auth/auth_data' in req.request.url:
            await req.fulfill(status=201,json={"baseResponse":{"ret":0}})
        elif late_index=="created" and '/cgi-bin/mmfinderassistant-bin/comment/list' in req.request.url:
            await req.fulfill(status=201,json={"errCode":0,"data":{"list":[{"commentId":"c1"}]}})
        elif '/cgi-bin/' in req.request.url:
            if late_post=="pager_deep":
                await req.fulfill(json={"data":{"list":[{"commentId":"c1","levelTwoComment":[
                    {"commentId":"old"},{"commentId":"fresh","commentTime":1704067202,"nickName":"新昵称"},
                    {"commentId":"wrong","objectId":"foreign"}]}]}})
            else:
                await req.fulfill(status=200,content_type="application/json",body='{"data":{"list":[{"commentId":"c1"}]}}')
        else:
            show=direct is True and req.request.url.split("?")[0]==direct_route
            markup=body+("<script>loaded()</script>" if show else "")
            if late_index and req.request.url.split("?")[0]==MANAGEMENT_ROUTE:
                scope="other-work" if late_index=="wrong_receipt" else obj
                markup+=(f'<div class="post-item" data-id="{obj}"><button>评论管理</button></div>'
                         f'<script>document.querySelector("button").onclick=()=>'
                         f'fetch("/cgi-bin/mmfinderassistant-bin/comment/list?objectId={scope}")</script>')
            if late_post and "/platform/post/list" in req.request.url:
                markup+='<button id="unrelated">评论</button>'
                if late_post in PAGER_CASES:
                    markup+=native_pager_fixture(late_post)
                if late_post in delayed_cases:
                    markup+='<nav><button id="mount">动态管理</button></nav>'
                    if late_post=="interrupted_list":
                        markup+='''<script>fetch("/cgi-bin/mmfinderassistant-bin/auth/auth_data")
                        .then(()=>fetch("/cgi-bin/mmfinderassistant-bin/post/post_list"))
                        .then(r=>r.json()).then(()=>setTimeout(loaded,350)).catch(()=>{})</script>'''
                    if late_post=="wait_pending":
                        markup+='<script>fetch("/cgi-bin/mmfinderassistant-bin/post/post_list").then(r=>r.json()).then(loaded)</script>'
                    if late_post=="wait_comment":
                        markup+='<script>loaded();document.querySelector("#list li").onclick=()=>{};</script>'
                if late_post in sidebar_cases:
                    controls={
                        "sidebar":'<a id="mount" href="/platform/post/list">动态管理</a>',
                        "sidebar_hash":'<li role="menuitem"><a id="mount" href="/#/platform/post/list">动态管理</a></li>',
                        "sidebar_expand":'<button aria-expanded="false" aria-controls="works">内容管理</button>'
                                         '<div id="works" hidden><span id="mount" role="menuitem">动态管理</span></div>',
                    }
                    markup+='<nav>'+controls.get(late_post,'<ul><li id="mount" role="menuitem">动态管理</li></ul>')+'</nav>'
                    markup+='''<script>
                    const expand=document.querySelector('[aria-controls=works]');
                    if(expand)expand.onclick=()=>{expand.setAttribute('aria-expanded','true');document.querySelector('#works').hidden=false};
                    document.querySelector('#mount').onclick=e=>{
                      e.preventDefault();
                      if(e.currentTarget.matches('a[href^="/#"]'))history.replaceState(null,'',e.currentTarget.href);
                      loaded();
                    };
                    </script>'''
                    if late_post=="sidebar_wrong":
                        markup+='<script>document.addEventListener("click",e=>{if(e.target.id==="mount")document.querySelector("#list li").onclick=()=>fetch("/cgi-bin/mmfinderassistant-bin/comment/list?objectId=other-work");});</script>'
                if late_post in ("dom_pages","indexed_pages"):
                    if late_post=="indexed_pages":
                        markup+='<script>fetch("/cgi-bin/mmfinderassistant-bin/post/post_list")</script>'
                    markup+='''<div class="post-item" data-object-id="older" style="margin-top:150vh"><button>评论</button></div>
                    <script>
                    let pages=0;
                    window.addEventListener('scroll',()=>{
                      if(++pages===1)document.querySelector('.post-item').style.marginTop='300vh';
                      else if(pages===2)loaded();
                    });</script>'''
                if late_post=="paged":
                    markup+='''<div class="post-item" data-object-id="older" style="margin-top:150vh">
                    <button>评论</button></div><script>
                    let pages=0;
                    window.addEventListener('scroll',async ()=>{
                      if(++pages===1){
                        await fetch('/cgi-bin/mmfinderassistant-bin/post/post_list?first').then(r=>r.json());
                        document.querySelector('.post-item').style.marginTop='300vh';
                      }else if(pages===2){
                        loaded();
                      }
                    });</script>'''
            await req.fulfill(status=200,content_type="text/html",body=markup)
    await page.route("**/*",route)
    async def wait(p,ms):
        nonlocal wait_ticks
        if late_post=="deadline":
            await asyncio.sleep(1)
        if late_post in delayed_cases and "/platform/post/list" in p.url and 0<ms<=600:
            wait_ticks+=1
            if late_post=="wait_pending" and wait_ticks==2:
                release_response.set()
            if ((late_post in ("wait_list","wait_wrong") and wait_ticks==2)
                    or (late_post=="wait_sidebar" and clicks==["动态管理"] and not await p.locator("#list li").count())):
                await p.evaluate("""async wrong=>{
                    await fetch('/cgi-bin/mmfinderassistant-bin/post/post_list').then(r=>r.json());
                    loaded();
                    if(wrong)document.querySelector('#list li').onclick=()=>fetch('/cgi-bin/mmfinderassistant-bin/comment/list?objectId=other');
                }""",late_post=="wait_wrong")
            if late_post=="wait_comment" and clicks==["评论管理"] and wait_ticks==2:
                await p.evaluate("() => fetch('/cgi-bin/mmfinderassistant-bin/comment/list?objectId=local-test-work').then(r=>r.json())")
        await asyncio.sleep(.03)
    async def scroll(p,delta):
        scrolls.append(delta)
        if late_index and p.url.split("?")[0]==MANAGEMENT_ROUTE:
            if late_index=="dom":
                await p.locator(".post-item").evaluate("(row,id)=>row.dataset.objectId=id",obj)
                return
            if late_index=="conflict":
                await p.locator(".post-item").evaluate("row=>row.dataset.objectId='other-work'")
            if late_index=="created":
                await p.evaluate("() => fetch('/cgi-bin/mmfinderassistant-bin/auth/auth_data').then(r=>r.json())")
            prefix="/micro/content" if late_index in ("matched","wrong_receipt","created") else ""
            await p.evaluate("prefix => fetch(prefix+'/cgi-bin/mmfinderassistant-bin/post/post_list').then(r=>r.json())",prefix)
        elif direct=="delayed" and p.url.split("?")[0]==direct_route and not clicks:
            await p.evaluate("loaded()")
        elif late_post:
            if "/platform/post/list" in p.url:
                if late_post in delayed_cases or late_post in PAGER_CASES:
                    return
                if late_post in sidebar_cases:
                    # Only the native sidebar control can mount this work list.
                    return
                if late_post in ("paged","dom_pages","indexed_pages"):
                    # Once the work is open the upstream entry scrolls comments.
                    assert clicks==["评论管理"] and delta==3000
                else:
                    await p.evaluate("loaded()")
        elif not direct and len(scrolls)==appear_after and p.url.split("?")[0]==MANAGEMENT_ROUTE:
            await p.evaluate("loaded()")
    async def click(loc,**kwargs):
        clicks.append(await loc.inner_text())
        await loc.click()
    async def create(*_): return page
    async def close(*_): await page.close()
    imports.update(_scroll_all_frames=scroll,human_wait=wait,DEFAULT_HUMAN_ENGINE=SimpleNamespace(click_locator=click),
                   _close_channels_page=close)
    code=source.decode(); start=code.index('async def fetch_channels_comments(')
    exec("from __future__ import annotations\n"+code[start:code.index("_COMMENT_INPUT =",start)],imports)
    direct_budget=8 if late_post in ("wait_list","wait_wrong","wait_pending","interrupted_list") else .1
    with patch.multiple("mediahub.channels_comment_patch",_POST_WINDOW=direct_budget,_MOUNT_WINDOW=.8,
                        _COMMENT_WINDOW=.8 if late_post=="wait_comment" else .1,
                        _READ_WINDOW=.1 if late_post=="deadline" else 60),patch.object(imports["_log"],"info") as logged:
        known={"c1","old"} if late_post=="pager_deep" else set()
        rows,err=await imports["fetch_channels_comments"](SimpleNamespace(new_page=create),None,obj,known,max_scrolls=appear_after)
    if late_post in PAGER_CASES:
        pages=[url.split("?page=")[-1] for url in calls if "/post/post_list?" in url]
        expected_pages={"pager_weui":["1","2","3","4"],"pager_micro":["1","2","3"],"pager_return":["2","1"]}.get(late_post,["2"])
        if late_post in ("pager_deep","pager_shallow"):
            expected_pages=[str(n) for n in range(1,12 if late_post=="pager_deep" else 4)]
            assert logged.call_args.args[1]["page_advances"]==len(expected_pages)-1
        assert pages==expected_pages,(late_post,pages,err,logged.call_args.args[1])
        if late_post=="pager_weui":
            summary=logged.call_args.args[1]
            assert summary["page_advances"]==3 and summary["post_peak"]==20,summary
        assert clicks==([] if late_post in ("pager_no_return","pager_shallow") else ["评论管理"]),(late_post,clicks)
        assert sum("/comment/list?" in url for url in calls)==len(clicks)
        if late_post=="pager_deep":
            assert not err and [r["commentId"] for r in rows]==["fresh"],(rows,err)
            assert rows[0]["rootCommentId"]=="c1" and rows[0]["nickname"]=="新昵称" and rows[0]["createtime"]==1704067202
        else:
            assert rows==([{"commentId":"c1"}] if expect_rows else []) and bool(err)!=expect_rows,(late_post,rows,err)
        return
    if late_post in delayed_cases:
        summary=logged.call_args.args[1]
        assert page.is_closed()
        if late_post=="deadline":
            assert not rows and "总时限" in err and summary["read_timeout"] and not clicks
            return
        expected=(["动态管理","评论管理"] if late_post=="wait_sidebar" else ["评论管理"])
        retries=int(late_post=="interrupted_list")
        assert summary["post_reloads"]==retries and summary["post_request_failures"]==retries,summary
        assert clicks==expected and sum("/platform/post/list" in u for u in calls)==1+retries,(late_post,calls,clicks,summary)
        assert sum("/comment/list?" in u for u in calls)==1
        assert bool(rows)==expect_rows and bool(err)!=expect_rows,(rows,err)
        if expect_rows:
            assert rows==[{"commentId":"c1"}],rows
        if late_post=="wait_comment":
            assert summary["native_wait"]["comment"]["stop"]=="verified" and summary["post_requests"]==0,summary
        else:
            stage="video_sidebar" if late_post=="wait_sidebar" else "video_direct"
            assert summary["post_requests"]==1+retries and summary["post_responses"]==1,summary
            assert summary["native_wait"][stage]["stop"] in ("response","rows_visible"),summary
            if late_post!="wait_sidebar":
                assert summary["post_sidebar_opens"]==0,summary
        return
    if late_post in sidebar_cases:
        expected=["内容管理"] if late_post=="sidebar_expand" else []
        assert clicks==expected+["动态管理","评论管理"],clicks
        assert sum("/comment/list?" in url for url in calls)==1
        if expect_rows:
            assert rows==[{"commentId":"c1"}] and not err,(rows,err)
        else:
            assert not rows and err,(rows,err)
        return
    if late_index:
        if late_index=="created":
            summary=logged.call_args.args[1]
            assert summary["response_status"]=={"auth_201":1,"post_201":1,"comment_201":1},summary
            assert summary["auth_results"]=={"ok":1} and summary["post_results"]=={"rows":1}
        assert sum("/post/post_list" in url for url in calls)==(0 if late_index=="dom" else 1)
        if expect_rows:
            assert rows==[{"commentId":"c1"}] and not err and clicks==["评论管理"],(rows,err,clicks)
        else:
            assert rows==[] and err and clicks==(["评论管理"] if late_index=="wrong_receipt" else []),(rows,err,clicks)
        assert sum("/comment/list?" in url for url in calls)==len(clicks)
        return
    if not expect_rows:
        assert rows==[] and any(label in err for label in ("未找到可见评论按钮","滚动后仍无可见评论入口")),(rows,err)
        assert not clicks and not any('/cgi-bin/' in url for url in calls)
        return
    assert not err and rows==[{"commentId":"c1"}],(rows,err)
    assert clicks==["评论管理"] and (direct or late_post or len(scrolls)==appear_after)
    if direct: assert direct_route+"?objectId="+obj in calls
    api=[u for u in calls if '/cgi-bin/' in u]
    assert len(api)==(2 if late_post in ("paged","indexed_pages") else 1),api
    if late_post=="paged":
        assert api[0].endswith("/post/post_list?first")
    assert api[-1].endswith("/comment/list?objectId="+obj)
    assert any('/platform/post/list' in u for u in calls)==bool(late_post)

async def exercise_nested_douyin_disclosure(browser):
    import ast
    from urllib.parse import urlsplit
    from unittest.mock import AsyncMock
    from mediahub.xhs_stats_patch import transform as transform_stats
    path="app/browser/fetcher.py"
    source=transform_stats(path,(Path(sys.argv[1])/path).read_bytes())[0]
    fetch=next(n for n in ast.parse(source).body if getattr(n,"name","")=="fetch_comments")
    endpoint="aweme/v1/web/comment/list"
    marker='<span data-e2e="comment-icon">评论</span>'
    nested=f'<button aria-label="查看评论">{marker}</button>'
    for markup,response_work,should_click in (
        (nested,"123",True),(nested,"456",True),(nested+nested,"123",False),
        (nested.replace("<span ","<span data-item-id='456' "),"123",False),
        (nested.replace(marker,marker+'<i role="button" aria-label="其他操作"></i>'),"123",False),
        ('<div id="captcha">验证</div>'+nested,"123",False),
    ):
        page=await browser.new_page()
        requests=[]
        received=asyncio.Event()
        async def route(req):
            url=req.request.url
            if url=="https://www.douyin.com/video/123":
                await req.fulfill(content_type="text/html",body='<meta charset="utf-8">'+markup+
                    f'<script>document.addEventListener("click",()=>fetch("/{endpoint}/?aweme_id={response_work}"))</script>')
            elif url==f"https://www.douyin.com/{endpoint}/?aweme_id={response_work}":
                requests.append(url)
                await req.fulfill(json={"status_code":0,"comments":[{"cid":"c","aweme_id":response_work}]})
                received.set()
            else:
                await req.abort()
        await page.route("**/*",route)
        waits=0
        async def wait(*_):
            nonlocal waits
            waits+=1
            if waits==2 and should_click:
                await asyncio.wait_for(received.wait(),3)
            await asyncio.sleep(.05)
        ns=dict(urlsplit=urlsplit,COMMENT_API=endpoint,human_wait=wait,
                _douyin_scroll_box=AsyncMock(),_FIND_COMMENT_SCROLL_BOX_JS="")
        exec("from __future__ import annotations\n"+ast.unparse(fetch),ns)
        rows,error=await ns["fetch_comments"](SimpleNamespace(new_page=AsyncMock(return_value=page)),
                                               None,"123",set(),max_scrolls=1)
        assert len(requests)==int(should_click),(requests,error)
        if should_click and response_work=="123":
            assert (rows,error)==([{"cid":"c","aweme_id":"123"}],"")
        else:
            reason="scope_mismatch" if should_click else "no_response"
            assert (rows,error)==([],"未拦截到评论("+reason+")"),(rows,error)

async def check_entry():
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(executable_path=os.environ.get("MEDIAHUB_TEST_CHROMIUM"))
        page=await browser.new_page()
        await page.route("**/*",lambda route:route.fulfill(status=200,content_type="text/html",body="<body></body>"))
        # Reuse the isolated browser for the other work-detail reader.
        from mediahub.xhs_stats_patch import open_douyin_comments
        await page.goto("https://www.douyin.com/video/123")
        await page.set_content('<button data-e2e="feed-comment-icon" onclick="this.innerText=1">评论</button>')
        assert await open_douyin_comments(page,"123",lambda:False)
        assert await page.locator("button").inner_text()=="1"
        await page.set_content("""<script>setTimeout(()=>document.body.innerHTML=
            '<button data-e2e="comment-icon">查看评论</button>',120)</script>""")
        assert await open_douyin_comments(page,"123",lambda:False)
        for markup in ('<form><button data-e2e="comment-icon">发送</button></form>',
                       '<div data-aweme-id="456"><button aria-label="查看评论">其他作品</button></div>',
                       '<button aria-label="查看评论">评论</button><button aria-label="查看评论">评论</button>',
                       '<button aria-label="查看评论">评论</button><div data-e2e="comment-list">已展开</div>',
                       '<button aria-label="查看评论">评论</button><div id="captcha">验证</div>'):
            await page.set_content(markup)
            assert not await open_douyin_comments(page,"123",lambda:False)
        await page.goto("https://channels.weixin.qq.com/platform/post/list")
        await page.set_content("""<base href="https://channels.weixin.qq.com/">
            <table><tbody><tr data-object-id="B"><td><button id="wrong">评论</button></td></tr>
            <tr><td><a href="/platform/post/list?objectId=A">作品A</a></td>
            <td><button id="right">评论</button></td></tr></tbody></table>""")
        clicked=[]
        async def click(loc,**kwargs):
            clicked.append(await loc.get_attribute("id"))
            await loc.click()
        assert await open_scoped_entry(page,"A",click)=="opened"
        assert clicked==["right"]
        assert await open_scoped_entry(page,"C",click)=="identity_mismatch"
        await page.set_content('<div data-object_id="A"><button id="icon-button" title="查看评论"><span>4</span></button></div>')
        assert await open_scoped_entry(page,"A",click)=="opened"
        assert clicked==["right","icon-button"]
        await page.set_content('<div data-object-id="A"><button>评论</button><button>评论</button></div>')
        assert await open_scoped_entry(page,"A",click)=="ambiguous"
        assert clicked==["right","icon-button"]
        await page.set_content('<div data-object-id="A"><a href="https://channels.weixin.qq.com/?objectId=B">另一个作品</a><button>评论</button></div>')
        assert await open_scoped_entry(page,"A",click)=="identity_mismatch"
        await page.set_content('<div><button>评论</button></div>')
        assert await open_scoped_entry(page,"A",click)=="unscoped"
        await page.set_content('<div><button>返回</button></div>')
        assert await open_scoped_entry(page,"A",click)=="no_control"
        await page.set_content('<div data-object-id="A"><button>评论</button></div>')
        async def failed_click(loc,**kwargs):
            raise RuntimeError("private details")
        assert await open_scoped_entry(page,"A",failed_click)=="click_failed"
        await page.set_content('<button>返回</button>'*801)
        assert await open_scoped_entry(page,"A",click)=="scan_incomplete"
        assert clicked==["right","icon-button"]
        # Inject the next render at the helper's wait boundary, without races.
        await page.set_content('<div data-object-id="A"><button>返回</button></div>')
        waits=[]
        async def render_late_control(seconds):
            waits.append(seconds)
            await page.set_content(
                '<div data-object-id="B"><button id="late-wrong">评论</button></div>'
                '<div data-object-id="A"><button id="late-right">评论</button></div>'
            )
        with patch("mediahub.channels_comment_patch.asyncio", SimpleNamespace(sleep=render_late_control)):
            assert await open_scoped_entry_when_ready(page,"A",click)=="opened"
            assert clicked==["right","icon-button","late-right"]
            assert waits==[0.6]
            await page.set_content('<div><button id="unscoped">评论</button></div>')
            assert await open_scoped_entry_when_ready(page,"A",click)=="unscoped"
            assert waits==[0.6]
            assert clicked==["right","icon-button","late-right"]
        # Never contact a real account or platform. All pages use synthetic HTML.
        await page.route("**/*",lambda route:route.fulfill(status=200,content_type="text/html",body="<body></body>"))
        await page.goto(MANAGEMENT_ROUTE)
        await page.set_content("""<h1>评论管理</h1><div role="listbox">
            <div id="wrong-work" role="option" data-object-id="B">另一作品 · 1</div>
            <div id="right-work" role="option" data-object-id="A">测试作品 · 1</div>
            </div><aside>全部评论</aside>""")
        assert await open_management_work(page,"A",click)=="opened"
        assert clicked[-1]=="right-work"
        await page.set_content("""<h1>评论管理</h1><div role="listbox">
            <div role="option" data-object-id="A">作品一</div>
            <div role="option" data-object-id="A">作品二</div></div>""")
        assert await open_management_work(page,"A",click)=="ambiguous"
        await page.set_content("""<h1>评论管理</h1><div role="listbox">
            <div role="option">无可靠标识</div>
            <div role="option" data-object-id="A"><button>删除</button></div></div>""")
        assert await open_management_work(page,"A",click)=="no_control"
        await page.goto("https://channels.weixin.qq.com/platform/post/list")
        assert await open_management_work(page,"A",click)=="missing"
        assert clicked.count("right-work")==1
        await page.goto(MANAGEMENT_ROUTE)
        fixture="""<div id="root"></div><script>
        document.querySelector("#root").attachShadow({mode:"open"}).innerHTML =
          '<h2>评论管理</h2><div role="listbox"><div id="nested" role="option" data-object-id="A">测试作品</div></div>';
        </script>"""
        await page.set_content('<iframe src="/child"></iframe><iframe src="https://example.org/frame"></iframe>')
        for f in page.frames[1:]:
            await f.set_content(fixture)
        assert await open_management_work(page,"A",click)=="opened"
        assert clicked[-1]=="nested"
        await page.evaluate("""() => {
            const el=document.createElement('iframe'); el.src='/second'; document.body.append(el);
        }""")
        await page.wait_for_selector('iframe[src="/second"]')
        f=await page.locator('iframe[src="/second"]').element_handle()
        second=await f.content_frame()
        await second.wait_for_url("**/second")
        await second.set_content(fixture)
        assert await open_management_work(page,"A",click)=="ambiguous"
        await page.evaluate("""() => document.querySelectorAll('iframe[src^="/"]').forEach(f=>f.remove())""")
        assert await open_management_work(page,"A",click)=="no_control"
        assert clicked.count("nested")==1
        # A Wujie-style about:srcdoc inherits its first-party origin; an
        # identically rendered sandboxed opaque frame cannot be used.
        await page.set_content('<iframe srcdoc="<h1>评论管理</h1>"></iframe><iframe sandbox srcdoc="<h1>评论管理</h1>"></iframe>')
        inner='<h1>评论管理</h1><div role="listbox"><div id="inherited" role="option" data-object-id="A">作品</div></div>'
        await page.locator('iframe').first.evaluate("(n,v)=>{n.srcdoc=v}",inner)
        await page.locator('iframe').last.evaluate("(n,v)=>{n.srcdoc=v}",inner)
        await page.frame_locator("iframe").first.locator("#inherited").wait_for()
        await page.frame_locator("iframe").last.locator("#inherited").wait_for()
        assert await open_management_work(page,"A",click)=="opened"
        assert clicked[-1]=="inherited"
        await page.locator("iframe").first.evaluate("n=>n.remove()")
        assert await open_management_work(page,"A",click)=="no_control"
        assert clicked.count("inherited")==1
        # Adapted read entrypoint, not just the selector. The target item is
        # inserted after the existing management-page scroll, then a native
        # click produces a first-party response scoped to this exact work.
        await exercise_patched_entry(browser,released704,expect_rows=False)
        await exercise_patched_entry(browser,fixed,expect_rows=True)
        # Prior release checked only after scroll one; the second pre-existing
        # scroll could render the correct control without ever checking it.
        await exercise_patched_entry(browser,released706,expect_rows=False,appear_after=2)
        await exercise_patched_entry(browser,fixed,expect_rows=True,appear_after=2)
        await exercise_patched_entry(browser,fixed,expect_rows=True,direct=True)
        await exercise_patched_entry(browser,fixed,expect_rows=True,direct="delayed")
        for case in ("sidebar","sidebar_menu","sidebar_hash","sidebar_expand"):
            await exercise_patched_entry(browser,fixed,expect_rows=True,late_post=case)
        await exercise_patched_entry(browser,fixed,expect_rows=False,late_post="sidebar_wrong")
        for case in ("wait_list","wait_pending","wait_sidebar","wait_comment","wait_wrong","deadline","interrupted_list"):
            await exercise_patched_entry(browser,fixed,expect_rows=case not in ("wait_wrong","deadline"),late_post=case)
        await reject_unsafe_work_pagers(page)
        for case in PAGER_CASES:
            await exercise_patched_entry(browser,fixed,expect_rows=case not in ("pager_wrong","pager_no_return","pager_shallow"),
                                         late_post=case,appear_after={"pager_deep":6,"pager_shallow":2}.get(case,3))
        await exercise_patched_entry(browser,fixed,expect_rows=True,late_post="dom_pages",appear_after=3)
        await exercise_patched_entry(browser,fixed,expect_rows=True,late_post="indexed_pages",appear_after=3)
        await exercise_patched_entry(browser,fixed,expect_rows=True,late_post=True)
        await exercise_patched_entry(browser,fixed,expect_rows=True,late_post="paged",appear_after=3)
        await page.set_content('<div class="post-item" data-finder-export-id="A"><ul role="menu"><li id="menu">评论管理</li></ul></div>')
        assert await open_scoped_entry(page,"A",click)=="opened" and clicked[-1]=="menu"
        await page.locator("#menu").evaluate("el=>el.dataset.objectId='other'")
        assert await open_scoped_entry(page,"A",click)=="identity_mismatch"
        side_route="https://channels.weixin.qq.com/platform/post/list"
        await page.goto(side_route)
        post_url="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/post/post_list"
        def indexed_probe():
            probe=CommentCapture("A")
            probe.enter_route(side_route)
            probe.ingest(post_url,200,None,{"data":{"list":[{"objectId":"A"}]}})
            probe.route_target=True
            return probe
        custom=('<div class="post-item" data-object-id="A">'
                '<span id="custom" style="cursor:pointer">查看评论</span></div>')
        await page.set_content(custom)
        assert await open_scoped_entry(page,"A",click)=="no_control"
        assert await open_scoped_entry(page,"A",click,indexed_probe())=="opened" and clicked[-1]=="custom"
        icon=custom.replace('id="custom"','id="metric" class="comment-action"').replace("查看评论","12")
        await page.set_content(icon)
        assert await open_scoped_entry(page,"A",click,indexed_probe())=="opened" and clicked[-1]=="metric"
        before=len(clicked)
        for html in (custom.replace('id="custom"','data-action="send"'),custom.replace("pointer","auto"),
                     icon.replace("comment-action","comment-action-delete"),custom.replace('id="A"','id="B"'),
                     custom.replace('<span','<button data-action="send"><span').replace('</span>','</span></button>').replace(
                         "查看评论","发送评论"),custom+custom):
            await page.set_content(html)
            assert await open_scoped_entry(page,"A",click,indexed_probe())!="opened",html
        assert len(clicked)==before
        lazy=custom.replace('class="post-item"','class="post-item" style="width:240px;height:60px" '
                            'onmouseenter="this.firstElementChild.hidden=false"').replace('<span','<span hidden')
        await page.mouse.move(800,620)
        await page.set_content(lazy+lazy)
        probe=indexed_probe()
        assert await open_scoped_entry(page,"A",click,probe)=="no_control" and not probe.entry_scans["video"].get("hover")
        await page.set_content(lazy)
        probe=indexed_probe()
        assert await open_scoped_entry(page,"A",click,probe)=="opened" and clicked[-1]=="custom"
        assert probe.entry_scans["video"]["hover"]=="done" and len(clicked)==before+1
        await page.mouse.move(800,620)
        await page.set_content(lazy.replace('this.firstElementChild','this.dataset.objectId=\'B\';this.firstElementChild'))
        probe=indexed_probe()
        assert await open_scoped_entry(page,"A",click,probe)=="identity_mismatch" and len(clicked)==before+1
        await page.mouse.move(800,620)
        await page.set_content('<nav><button id="global">评论管理</button></nav>'+
                               lazy.replace("post-item","postItem_abc").replace("data-object-id","data-objectid"))
        probe=indexed_probe()
        assert await open_scoped_entry(page,"A",click,probe)=="opened" and clicked[-1]=="custom"
        assert probe.entry_scans["video"]["hover"]=="done" and len(clicked)==before+2
        for attr in ('data-action="send"','aria-pressed="false"','title="关闭评论"'):
            await page.set_content(f'<div data-objectid="A"><button {attr}><span title="查看评论">评论管理</span></button></div>')
            assert await open_scoped_entry(page,"A",click,indexed_probe())!="opened"
        assert len(clicked)==before+2
        # An indexed card without a semantic row or a visible action.
        # Never select by its list offset or the text of the title alone.
        thumbnail="https://channels.weixin.qq.com/post-cover.jpg"
        item=(f'<div class="mediaList"><div class="listItem" style="width:240px;height:100px" '
              f'onmouseenter="this.lastElementChild.hidden=false"><img src="{thumbnail}">'
              '<span>完整标题</span><span class="metrics" id="nested-count" style="cursor:pointer" hidden>5条评论</span></div></div>')
        def preview_probe():
            p=CommentCapture("A")
            p.enter_route(side_route)
            p.ingest(post_url,201,None,{"errCode":0,"data":{"list":[{"objectId":"A","title":"完整标题","coverUrl":thumbnail}]}})
            assert p.indexed_target() and len(p.previews())==1
            p.route_target=True
            return p
        await page.mouse.move(800,620)
        await page.set_content(item)
        probe=preview_probe()
        result=await open_scoped_entry(page,"A",click,probe)
        assert result=="opened" and clicked[-1]=="nested-count",(result,probe.entry_scans)
        count=len(clicked)
        for markup in (item+item,item.replace("完整标题","其他标题"),item.replace(thumbnail,thumbnail+"2"),
                       item.replace('class="metrics"','class="caption"'),
                       item.replace('class="listItem"','class="listItem" data-id="B"')):
            await page.mouse.move(800,620)
            await page.set_content(markup)
            assert await open_scoped_entry(page,"A",click,preview_probe())!="opened"
        assert len(clicked)==count
        await page.set_content(item.replace('class="mediaList"','class="plain"'))
        probe=preview_probe()
        assert await open_scoped_entry(page,"A",click,probe)!="opened"
        assert probe.entry_scans["video"]["artSeen"]==1 and probe.entry_scans["video"]["titleSeen"]==1
        assert len(clicked)==count
        # Open components are visible to the locator as well as the
        # uniqueness pass. A document-only scan used to find zero peers.
        async def component(cards,extra=""):
            await page.mouse.move(800,620)
            await page.set_content(extra+"<section id='holder'></section>")
            await page.evaluate("""cards=>{
                for(const card of cards){
                    const host=document.createElement('article-list');
                    document.querySelector('#holder').appendChild(host);
                    host.attachShadow({mode:'open'}).innerHTML=card;
                }
            }""",cards)
        numeric=item.replace('class="metrics"','class="post-comment"').replace('5条评论','5')
        await component([numeric])
        probe=preview_probe()
        result=await open_scoped_entry(page,"A",click,probe)
        assert result=="opened" and clicked[-1]=="nested-count",(result,probe.entry_scans)
        observed=probe.entry_scans["video"]
        assert observed["shadow"]==observed["paired"]==1 and observed["hover"]=="done"
        assert observed["rowControls"]["pointers"]>=1
        # A naked count has no meaning. Require explicit comment semantics
        # on a visible sibling glyph or a tooltip belonging to that count.
        plain=numeric.replace("post-comment","data-item")
        glyph='<i class="weui-desktop-icon-comment" style="display:inline-block;width:10px;height:10px"></i>'
        badge=plain.replace(">5</span>",f'>{glyph}<span>5</span></span>')
        for card in (badge,badge.replace(glyph,'<svg width="10" height="10"><use href="#icon-comment"/></svg>'),
                     plain.replace('class="data-item"','data-tooltip="评论数"')):
            await component([card])
            probe=preview_probe()
            result=await open_scoped_entry(page,"A",click,probe)
            assert result=="opened" and clicked[-1]=="nested-count",(result,probe.entry_scans)
        # The number can be static when only the icon opens the drawer.
        active_icon=badge.replace('style="cursor:pointer"','style="cursor:default"').replace(
            'style="display:inline-block;', 'id="comment-glyph" style="cursor:pointer;display:inline-block;')
        await component([active_icon])
        probe=preview_probe()
        result=await open_scoped_entry(page,"A",click,probe)
        assert result=="opened" and clicked[-1]=="comment-glyph",(result,probe.entry_scans)
        assert probe.entry_scans["video"]["rowControls"]["hintActions"]==1
        # A non-interactive comment hint plus one separately positioned
        # named icon on an indexed shadow card. Neither suffices alone.
        metric='<span class="comment-stat"><span>5</span><span>次</span></span>'
        drawer=('<span hidden><i class="weui-desktop-icon-btn__comment" id="standalone" '
                'style="display:inline-block;width:16px;height:16px;cursor:pointer"></i></span>')
        separate=plain[:plain.index('<span class="data-item"')]+metric+drawer+'</div></div>'
        for cls in ("weui-desktop-icon-btn__comment","icon_comment","commentIcon","icon-common-comment",
                    "iconfont native-drawer-comment","weui-desktop-icon wx_finder_comment"):
            await component([separate.replace("weui-desktop-icon-btn__comment",cls)])
            probe=preview_probe()
            result=await open_scoped_entry(page,"A",click,probe)
            assert result=="opened" and clicked[-1]=="standalone",(result,probe.entry_scans,cls)
        count=len(clicked)
        for card in (separate.replace(metric,""),separate.replace("完整标题","其他标题"),
                     separate.replace('id="standalone"','id="standalone" aria-expanded="false"'),
                     separate.replace("weui-desktop-icon-btn__comment","comment-operation"),
                     separate.replace("weui-desktop-icon-btn__comment","icon_comment switch"),
                     separate.replace("weui-desktop-icon-btn__comment","enable-comment"),
                     separate.replace("weui-desktop-icon-btn__comment","disable-comment"),
                     separate.replace("weui-desktop-icon-btn__comment","write-comment"),
                     separate.replace("weui-desktop-icon-btn__comment","iconfont wx-toggle-comment"),
                     separate.replace("weui-desktop-icon-btn__comment","iconfont wx-filter-comment"),
                     separate.replace("weui-desktop-icon-btn__comment","iconfont wx-new-comment"),
                     separate.replace("comment-stat","comment-setting"),
                     separate.replace("weui-desktop-icon-btn__comment","icon-comment-edit"),
                     separate.replace("<span hidden>",'<span hidden data-action="send">'),
                     separate.replace(metric,metric+metric),
                     separate.replace('id="standalone"','id="standalone" onmouseenter="this.closest(\'.listItem\').dataset.id=\'B\'"')):
            await component([card])
            assert await open_scoped_entry(page,"A",click,preview_probe())!="opened",card
        assert len(clicked)==count
        # Native operation glyph plus a separate passive count. The
        # server, DOM, title and cover must all still agree after hover.
        native=separate.replace("weui-desktop-icon-btn__comment","weui-desktop-icon-operation__comment").replace(
            metric,'<div><i class="stat-comment" style="display:inline-block;width:8px;height:8px"></i><span>5</span></div>')
        for card,number,ok in ((native,5,True),(native.replace('id="standalone"','id="standalone" role="img"'),5,True),
                               (native,4,False),(native,None,False),(native,"5万",False),
                               (native.replace("stat-comment","stat-like"),5,False),
                               (native.replace("operation__comment","delete-comment"),5,False),
                               (native.replace("operation__comment","enable-comment"),5,False),
                               (native.replace("operation__comment","write-comment"),5,False),
                               (native.replace("operation__comment","operation__comment switch"),5,False),
                               (native.replace('id="standalone"','id="standalone" aria-checked="false"'),5,False)):
            await component([card])
            probe=preview_probe()
            probe.index_posts(201,{"errCode":0,"data":{"list":[{"objectId":"A","monotonicData":{
                "countInfo":{"commentCount":number}}}]}})
            before=len(clicked)
            status=await open_scoped_entry(page,"A",click,probe)
            assert (status=="opened")==ok and len(clicked)==before+int(ok),(status,probe.entry_scans,card)
            if ok:
                assert clicked[-1]=="standalone" and probe.entry_scans["video"]["glyphGate"]=="matched_count"
        probe=preview_probe()
        probe.index_posts(201,{"errCode":0,"data":{"list":[{"objectId":"A","commentCount":5,"countInfo":{"commentCount":4}}]}})
        assert probe.target_count() is None
        # Reordering in the list after the full scan must not re-target
        # the click. A replaced or repurposed icon still cancels the read.
        loc_type=type(page.locator("body"))
        evaluate_all=loc_type.evaluate_all
        for mutation,expected in (("prepend","opened"),("replace","changed"),("switch","changed"),("count","changed"),
                                  ("competing","changed")):
            await component([native])
            probe=preview_probe()
            probe.index_posts(201,{"errCode":0,"data":{"list":[{"objectId":"A","commentCount":5}]}})
            modified=[]
            async def shift(loc,expression,arg=None):
                result=await evaluate_all(loc,expression,arg)
                if isinstance(result,dict) and result.get("glyphGate")=="matched_count" and result.get("indexes") and not modified:
                    modified.append(True)
                    await page.locator("#standalone").evaluate("""(n,how)=>{
                        if(how==='prepend'){
                            const b=document.createElement('button');
                            b.id='unrelated'; b.textContent='其他'; b.style.position='absolute';
                            n.getRootNode().prepend(b);
                        }else if(how==='replace')n.replaceWith(n.cloneNode(true));
                        else if(how==='switch')n.setAttribute('aria-pressed','true');
                        else if(how==='competing'){
                            const b=document.createElement('button');
                            b.textContent='查看评论'; b.id='extra'; b.setAttribute('data-object-id','A');
                            n.getRootNode().appendChild(b);
                        }else n.getRootNode().querySelector('.stat-comment').nextElementSibling.innerText='6';
                    }""",mutation)
                return result
            before=len(clicked)
            with patch.object(loc_type,"evaluate_all",shift):
                status=await open_scoped_entry(page,"A",click,probe)
            assert modified and status==expected,(mutation,status,probe.entry_scans)
            assert clicked[before:]==(["standalone"] if expected=="opened" else [])
            if expected=="opened":
                assert probe.entry_scans["video"]["recheck"]=="pinned"
                assert probe.entry_scans["video"]["finalMatches"]==1
            elif mutation=="competing":
                assert probe.entry_scans["video"]["finalMatches"]==2,probe.entry_scans
        # A unique glyph can be separate from all numeric counters. A
        # global, unlinked, hidden or unsafe tooltip cannot authorize a click.
        tooltip=('<span class="weui-desktop-tooltip__wrp" hidden>'
                 '<i id="drawer-icon" class="comment-operation" style="display:inline-block;width:20px;height:20px;cursor:pointer" '
                 'onmouseenter="this.nextElementSibling.hidden=false"></i>'
                 '<span role="tooltip" id="local-tip" hidden>查看评论</span></span>')
        card_with_tip=plain[:plain.index('<span class="data-item"')]+tooltip+'</div></div>'
        for markup in (card_with_tip,card_with_tip.replace("查看评论","评论"),
                card_with_tip.replace("weui-desktop-tooltip__wrp","weui-desktop-popover").replace(
                    'role="tooltip"','class="weui-desktop-popover__inner"').replace("查看评论","作品评论"),
                card_with_tip.replace("comment-operation","icon-view-comments").replace(
                    "weui-desktop-tooltip__wrp","actions").replace("nextElementSibling.hidden=false","nextElementSibling.hidden=true"),
                card_with_tip.replace("weui-desktop-tooltip__wrp","actions").replace(
                'id="drawer-icon"','id="drawer-icon" aria-describedby="local-tip"')):
            await component([markup])
            probe=preview_probe()
            result=await open_scoped_entry(page,"A",click,probe)
            assert result=="opened" and clicked[-1]=="drawer-icon",(result,probe.entry_scans,markup,
                await page.locator("#drawer-icon").evaluate("""n=>[n.matches(':hover'),n.nextElementSibling.hidden,
                    n.nextElementSibling.innerText,n.parentElement.childElementCount]"""))
            assert probe.entry_scans["video"]["hintHover"]=="done"
        count=len(clicked)
        for markup in (card_with_tip.replace("weui-desktop-tooltip__wrp","unlinked"),
                       card_with_tip.replace("查看评论","关闭评论"),
                       card_with_tip.replace("查看评论","发表评论"),
                       card_with_tip.replace("查看评论","评论").replace('id="drawer-icon"','id="drawer-icon" data-content="开启评论"'),
                       card_with_tip.replace("查看评论","评论设置"),
                       card_with_tip.replace("nextElementSibling.hidden=false","nextElementSibling.hidden=true"),
                       card_with_tip.replace("完整标题","其他标题"),
                       card_with_tip.replace('id="drawer-icon"','id="drawer-icon" data-action="send"'),
                       card_with_tip.replace('id="drawer-icon"','id="drawer-icon" aria-pressed="false"'),
                       card_with_tip.replace("comment-operation","comment-delete"),
                       card_with_tip.replace("hidden=false","hidden=false;this.closest('.listItem').dataset.id='B'")):
            await component([markup],'<span role="tooltip">查看评论</span>')
            assert await open_scoped_entry(page,"A",click,preview_probe())!="opened",markup
        assert len(clicked)==count
        for card in (active_icon.replace("cursor:pointer","cursor:default"),
                     active_icon.replace("icon-comment","icon-like"),active_icon.replace("完整标题","其他标题"),
                     active_icon.replace("<i ",'<i title="删除" '),active_icon.replace("<i ",'<i aria-pressed="true" '),
                     active_icon.replace("data-item","caption"),active_icon.replace("5</span>","查看</span>"),
                     plain,badge.replace("icon-comment","icon-like"),badge.replace("icon-comment","icon-comment-edit"),
                     badge.replace("<i ",'<i data-action="delete" '),badge.replace("display:inline-block","display:none"),
                     badge.replace("data-item","caption"),badge.replace("完整标题","另一个标题"),
                     badge.replace('id="nested-count"','data-action="send"'),
                     badge.replace('id="nested-count"','data-original-title="关闭评论"'),
                     badge.replace('class="listItem"','class="listItem" data-key="B"')):
            await component([card])
            assert await open_scoped_entry(page,"A",click,preview_probe())!="opened"
        assert len(clicked)==count
        for cards,light in (([numeric,numeric],""),([numeric],item),
                            ([numeric.replace("完整标题","另一个标题"),numeric.replace(thumbnail,thumbnail+"2")],""),
                            ([numeric.replace("post-comment","delete-comment")],""),
                            ([numeric.replace("post-comment","caption comment")],""),
                            ([numeric.replace('class="listItem"','class="listItem" data-key="B"')],"")):
            await component(cards,light)
            assert await open_scoped_entry(page,"A",click,preview_probe())!="opened"
        await component([numeric])
        await page.locator("article-list").evaluate("n=>n.dataset.objectId='B'")
        assert await open_scoped_entry(page,"A",click,preview_probe())!="opened"
        assert len(clicked)==count
        await page.goto(side_route)
        for markup,status in (
                ('<main><button>动态管理</button></main>',"no_link"),
                ('<main><div class="content-menu"><span>动态管理</span></div></main>',"no_link"),
                ('<nav><div data-route="/wrong"><span>动态管理</span></div></nav>',"no_link"),
                ('<nav><span>动态管理</span><div>动态管理</div></nav>',"ambiguous"),
                ('<nav><div aria-disabled="true"><span>动态管理</span></div></nav>',"no_link"),
                ('<nav><button>图文</button><button>动态管理设置</button></nav>',"no_link"),
                ('<nav><button data-route="/platform/post/finderNewLifePostList">动态管理</button></nav>',"no_link"),
                ('<nav><a href="javascript:void(0)">动态管理</a></nav>',"no_link"),
                ('<nav><a href="#">动态管理</a></nav>',"no_link"),
                ('<nav><a href="/#/platform/post/list?objectId=other">动态管理</a></nav>',"no_link"),
                ('<nav><button aria-expanded="false" aria-controls="other">内容管理</button></nav><main id="other"></main>',"no_link"),
                ('<nav><button role="menuitem">动态管理</button><li>动态管理</li></nav>',"ambiguous"),
                ('<form><nav><button>动态管理</button></nav></form>',"no_link"),
                ('<nav><a href="https://example.invalid/platform/post/list">列表</a></nav>',"no_link"),
                ('<nav><a href="/platform/post/list?objectId=other">列表</a></nav>',"no_link"),
                ('<base target="_blank"><nav><a href="/platform/post/list">新窗口</a></nav>',"no_link"),
                ('<nav><a href="/platform/post/list">一</a><a href="/platform/post/list">二</a></nav>',"ambiguous"),
                ('<nav><a href="/platform/post/list">列表</a></nav><div class="post-item">作品</div>',"rows_visible")):
            await page.set_content(markup)
            async def unexpected_click(*args,**kwargs):
                raise AssertionError("unexpected navigation")
            assert await mount_post_sidebar(page,side_route,unexpected_click,CommentCapture("A"))==status
        await page.set_content('<div class="finder-menu"><div><span id="native-menu">动态管理</span></div></div>')
        probe=CommentCapture("A")
        assert await mount_post_sidebar(page,side_route,click,probe)=="opened"
        assert clicked[-1]=="native-menu" and probe.summary()["post_menu_candidates"]==1
        await page.set_content('<nav><wujie-app></wujie-app></nav>')
        await page.evaluate("""()=>{document.querySelector('wujie-app').attachShadow({mode:'open'})
            .innerHTML='<div><span id="shadow-menu">动态管理</span></div>'}""")
        assert await mount_post_sidebar(page,side_route,click,CommentCapture("A"))=="opened"
        assert clicked[-1]=="shadow-menu"
        await page.locator("nav").evaluate("n=>n.setAttribute('aria-disabled','true')")
        assert await mount_post_sidebar(page,side_route,unexpected_click,CommentCapture("A"))=="no_link"
        from mediahub.channels_comment_patch import post_list
        api="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/post/post_list"
        assert post_list(api+"_v2?cursor=1") and not post_list(api+"_different")
        assert not post_list(api.replace("channels.weixin.qq.com","example.invalid"))
        micro=api.replace("/cgi-bin/","/micro/content/cgi-bin/")
        assert post_list(micro) and post_list(micro.replace("/post/","/statistic/"))
        for invalid in (micro.replace("content","interaction"),micro.replace("content","unknown"),
                        micro.replace("https:","http:"),micro.replace(".com/",".com.invalid/"),
                        micro+"_extra",micro+"/data","https://channels.weixin.qq.com/?next="+micro):
            assert not post_list(invalid),invalid
        auth=api.replace("post/post_list","auth/auth_data")
        evidence=CommentCapture("A")
        evidence.ingest(auth,200,None,{"baseResponse":{"ret":0}})
        evidence.ingest(auth,200,None,{"code":1})
        evidence.ingest(auth,200,None,{})
        assert evidence.summary()["auth_results"]=={"ok":1,"rejected":1,"unknown":1}
        assert not evidence.verified and not evidence.seen
        evidence.ingest(auth,429,None,None)
        assert evidence.hard_error and not evidence.verified
        probe.enter_route(side_route)
        probe.post_requested(type("Request",(),{"url":api+"_preview?private=secret","resource_type":"xhr"})())
        assert probe.summary()["other_list_api"]=={"post":1} and "secret" not in str(probe.summary())
        assert not probe.post_busy()
        article_route="https://channels.weixin.qq.com/platform/post/finderNewLifePostList"
        assert on_post_list("https://channels.weixin.qq.com/#/platform/post/list",side_route)
        assert not on_post_list(article_route+"#/platform/post/list",side_route)
        assert not on_post_list(side_route+"?objectId=other#/platform/post/list",side_route)
        assert not on_post_list("https://example.invalid/#/platform/post/list",side_route)
        await page.goto(article_route)
        await page.set_content('<aside><button>动态管理</button><button id="article-list">图文</button></aside>')
        assert await mount_post_sidebar(page,article_route,click,CommentCapture("A"))=="opened"
        assert clicked[-1]=="article-list"
        for outcome in ("matched","conflict","wrong_receipt","created"):
            await exercise_patched_entry(browser,fixed,expect_rows=outcome in ("matched","created"),late_index=outcome)
        await exercise_patched_entry(browser,fixed,expect_rows=True,late_index="dom")
        await exercise_nested_douyin_disclosure(browser)
        await page.set_content('<ul><li><a href="/#/platform/post/list?finderObjectId=A">作品</a>'
                               '<button id="hash-button">查看评论</button></li></ul>')
        assert await open_scoped_entry(page,"A",click)=="opened" and clicked[-1]=="hash-button"
        await page.locator("a").evaluate("a=>a.href='/?objectId=B#/platform/post/list?finderObjectId=A'")
        assert await open_scoped_entry(page,"A",click)=="identity_mismatch"
        await page.goto("https://channels.weixin.qq.com/platform/comment?objectId=A")
        await page.set_content('<h2>评论管理</h2><ul role="listbox"><li role="option" id="nested-id"><span data-exportid="A">目标作品</span></li></ul>')
        assert await open_management_work(page,"A",click)=="opened"
        assert clicked[-1]=="nested-id"
        await page.set_content('<h2>评论管理</h2><ul role="listbox"><li data-finder-object-id="A" id="finder">目标作品</li></ul>')
        assert await open_management_work(page,"A",click)=="opened" and clicked[-1]=="finder"
        await page.locator("#finder").evaluate("e=>{e.removeAttribute('data-finder-object-id');e.setAttribute('data-finder-export-id','A')}")
        assert await open_management_work(page,"A",click)=="opened" and clicked[-1]=="finder"
        await page.locator("#finder").evaluate("e=>e.dataset.objectId='B'")
        assert await open_management_work(page,"A",click)=="no_control"
        await page.set_content('<h2>评论管理</h2><ul role="listbox"><li role="option" id="nested-id"><span data-exportid="A">目标作品</span></li></ul>')
        await page.locator("#nested-id").evaluate("e=>e.dataset.objectId='B'")
        assert await open_management_work(page,"A",click)=="no_control"
        await page.set_content('<div data-objectid="A"><span id="counter" class="commentCount">3</span></div>')
        assert await open_scoped_entry(page,"A",click)=="opened"
        assert clicked[-1]=="counter"
        await page.set_content('<a href="https://example.invalid/" data-objectid="A">评论</a>')
        assert await open_scoped_entry(page,"A",click)=="no_control"
        await page.set_content('<table><tr data-row-key="A"><td><button id="row-key">评论</button></td></tr></table>')
        assert await open_scoped_entry(page,"A",click)=="opened" and clicked[-1]=="row-key"
        probe=CommentCapture("A")
        post="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/post/post_list"
        await page.set_content('<div class="post-item" data-id="A"><button id="new-row">评论</button></div>')
        assert await open_scoped_entry(page,"A",click,probe)=="unscoped"
        probe.ingest(post,200,None,{"data":{"list":[{"objectId":"A"}]}})
        assert await open_scoped_entry(page,"A",click,probe)=="opened" and clicked[-1]=="new-row"
        await page.locator(".post-item").evaluate("e=>e.dataset.objectId='B'")
        assert await open_scoped_entry(page,"A",click,probe)=="identity_mismatch"
        cover="https://channels.weixin.qq.com/cover.jpg"
        probe.ingest(post,200,None,{"data":{"list":[{"objectId":"A","title":"完整 标题","coverUrl":cover}]}})
        await page.set_content(f'<ul><li><img src="{cover}"><span>其他标题</span><button>评论</button></li>'
                               f'<li id="work"><img src="{cover}"><span>完整   标题</span><button id="bound">评论</button></li></ul>')
        assert await open_scoped_entry(page,"A",click)=="unscoped"
        assert await open_scoped_entry(page,"A",click,probe)=="opened" and clicked[-1]=="bound"
        original=await page.content()
        for inner in ('<li id="menu-preview">评论管理</li>',
                      '<li><button id="menu-preview">查看评论</button></li>'):
            row=f'<div class="post-item"><img src="{cover}"><span>完整 标题</span><ul role="menu">{inner}</ul></div>'
            await page.set_content(row)
            assert await open_scoped_entry(page,"A",click,probe)=="opened" and clicked[-1]=="menu-preview"
            await page.set_content(row+row)
            assert await open_scoped_entry(page,"A",click,probe)!="opened"
            await page.set_content(row.replace('<li','<li data-object-id="B"'))
            assert await open_scoped_entry(page,"A",click,probe)!="opened"
            await page.set_content(row.replace('role="menu"','role="list"'))
            assert await open_scoped_entry(page,"A",click,probe)!="opened"
        await page.set_content(original)
        count=len(clicked)
        await page.locator("#work").evaluate("e=>e.dataset.rowKey='B'")
        await page.locator("#bound").evaluate("e=>e.dataset.objectId='A'")
        assert await open_scoped_entry(page,"A",click,probe)!="opened"
        await page.locator("#work").evaluate("e=>delete e.dataset.rowKey")
        await page.locator("#bound").evaluate("e=>delete e.dataset.objectId")
        probe.ingest(post,200,None,{"data":{"list":[{"objectId":"B","title":"完整 标题","coverUrl":cover}]}})
        assert await open_scoped_entry(page,"A",click,probe)=="unscoped" and len(clicked)==count
        probe=CommentCapture("A")
        thumb=cover+"?thumb=small"
        probe.ingest(post,200,None,{"data":{"list":[{"objectId":"A","desc":{
            "description":"完整标题","shortTitle":"短标题","media":[{"coverUrl":cover,"thumbUrl":thumb}]}}]}})
        card=(f'<div class="weui-desktop-list__item"><video poster="{thumb}"></video>'
              '<div>完整标题</div><button id="poster">查看评论</button></div>')
        await page.set_content(card)
        assert await open_scoped_entry(page,"A",click,probe)=="opened" and clicked[-1]=="poster"
        alt=card.replace(f'<video poster="{thumb}"></video>',f'<div class="cover" style="background-image:url({thumb})"></div>')
        await page.set_content(alt)
        assert await open_scoped_entry(page,"A",click,probe)=="opened" and clicked[-1]=="poster"
        before=len(clicked)
        for markup in (card+card,card.replace(thumb,thumb+"2"),card.replace("完整标题","其他标题"),
                       card.replace("<div>完整标题","<div hidden>完整标题"),
                       alt.replace('class="weui-desktop-list__item"','class="weui-desktop-list__item" data-object-id="B"')):
            await page.set_content(markup)
            assert await open_scoped_entry(page,"A",click,probe)!="opened" and len(clicked)==before
        await page.set_content(f'<div class="video-item"><img src="{thumb}"><span>短标题</span>'
                               '<button id="short">查看评论</button></div>')
        assert await open_scoped_entry(page,"A",click,probe)=="opened" and clicked[-1]=="short"
        await page.locator("img").evaluate("(el,url)=>el.src=url",thumb+"2")
        assert await open_scoped_entry(page,"A",click,probe)=="unscoped"
        await page.locator("img").evaluate("(el,url)=>el.src=url",thumb)
        probe.ingest(post,200,None,{"data":{"list":[{"objectId":"B","title":"短标题","thumbUrl":thumb}]}})
        assert await open_scoped_entry(page,"A",click,probe)=="unscoped"
        probe=CommentCapture("A")
        probe.ingest(post,200,None,{"data":{"list":[{"objectId":"A","exportId":"E"}]}})
        await page.set_content('<div class="feed-item" data-rowkey="E"><button id="alternate">评论</button></div>')
        assert await open_scoped_entry(page,"A",click,probe)=="opened" and clicked[-1]=="alternate"
        await page.locator("button").evaluate("e=>e.dataset.objectId='B'")
        assert await open_scoped_entry(page,"A",click,probe)!="opened"
        await page.set_content('<div><button id="hydrating">评论</button></div>')
        async def late_identity(seconds):
            await page.locator("button").evaluate("e=>e.dataset.objectId='A'")
        with patch("mediahub.channels_comment_patch.asyncio", SimpleNamespace(sleep=late_identity)):
            assert await open_scoped_entry_when_ready(page,"A",click,probe)=="opened"
            assert clicked[-1]=="hydrating"
        await page.goto(MANAGEMENT_ROUTE)
        await page.set_content('<h2>评论管理</h2><ul role="listbox"><li data-row-key="E" id="alias-option">视频</li></ul>')
        assert await open_management_work(page,"A",click)=="no_control"
        assert await open_management_work(page,"A",click,probe)=="opened"
        assert clicked[-1]=="alias-option"
        await page.locator("li").evaluate("e=>e.dataset.objectId='B'")
        assert await open_management_work(page,"A",click,probe)=="no_control"
        await browser.close()
asyncio.run(check_entry())
