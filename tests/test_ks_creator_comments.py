"""Synthetic CP responses. No login, external requests, sends or notifications."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mediahub import ks_creator_comments as reader


ROOT=dict(commentId="a",content="正文",timestamp=1700000000123,user={"name":"甲"})
CHILD=dict(commentId="b",content="回复",createTime=1700000001)
IDS={"abc","123"}


class CreatorComments(unittest.TestCase):
    def test_ownership_paging_and_missing_fields(self):
        row=dict(ROOT,photoId=123,subComments=[CHILD])
        page=dict(result=1,data=dict(list=[row],total=2))
        accepted,error=reader.parse_page(page,{"abc"},IDS,2)
        self.assertFalse(error)
        self.assertEqual([(r["comment_id"],r["reply_to"],r["create_time"]) for r in accepted],
                         [("a","",1700000000),("b","a",1700000001)])
        self.assertEqual(accepted[0]["user_nickname"],"甲")
        self.assertEqual(reader.parse_page(page,{"999"},IDS,2),([],"ks_comments_scope"))
        for wrong in (dict(page,result=109),dict(page,photoId=999),dict(page,data={"list":[]}),
                      dict(page,data={"list":[dict(row,photoId="other")]})):
            self.assertFalse(reader.parse_page(wrong,{"abc"},IDS,2)[0])
        for invalid in (dict(ROOT,commentId=False),dict(ROOT,content=" "),dict(ROOT,timestamp=0)):
            self.assertFalse(reader.parse_page(dict(code=0,comments=[invalid]),IDS,IDS,1)[0])
        for change in ({"hasMore":True},{"total":9},{"list":[dict(row,replyCount=3)]},
                       {"hasMore":False,"nextCursor":"more"}):
            small=dict(page,data=dict(page["data"],**change))
            self.assertEqual(reader.parse_page(small,{"123"},IDS,2)[1],"ks_comments_partial")

    def test_embedded_sub_comment_list_requires_bound_visible_parent_and_work(self):
        child=dict(CHILD,photoId=123,rootCommentId="a")
        root=dict(ROOT,photoId=123)
        def read(reply=child,total=1,**extras):
            entry=dict(comment=root,replyCount=total,subCommentList=[reply],**extras)
            return reader.parse_page(dict(result=1,comments=[entry]),{"123"},IDS,2)
        rows,error=read()
        self.assertEqual(([(r["comment_id"],r["reply_to"]) for r in rows],error),([("a",""),("b","a")],""))
        for edits in (dict(photoId=456),dict(photoId=None),dict(rootCommentId="wrong"),dict(parentCommentId="b"),
                      dict(rootCommentId=None),dict(hidden=True),dict(createTime=1699999999)):
            rows,error=read(dict(child,**edits))
            self.assertEqual(([r["comment_id"] for r in rows],error),(["a"],"ks_comments_partial"))
        for opts in (dict(total=0),dict(subComments=[]),dict(subComments=[dict(child,content="冲突")])):
            rows,error=read(**opts)
            self.assertEqual(([r["comment_id"] for r in rows],error),(["a"],"ks_comments_partial"))
        for opts in (dict(commentId="another"),dict(parentCommentId="b"),dict(hidden=True),dict(isDeleted=True)):
            self.assertFalse(read(**opts)[0])
        self.assertEqual(read(total=2)[1],"ks_comments_partial")
        self.assertEqual(read(replies=[child])[1],"")

    def test_wrapped_replies_need_one_verified_work_and_one_parent(self):
        root=dict(ROOT,photoId=123,replyCount=1)
        child=dict(CHILD,photoId=123,rootCommentId="a")
        for key in (*reader._SCOPED_CHILD_LISTS,"subComments"):
            def read(native,**kwargs):
                entry=dict(comment=native,**kwargs)
                return reader.parse_page(dict(result=1,comments=[dict(root,**{key:[entry]})]),{"123"},IDS,2)
            rows,error=read(child,commentId="b")
            self.assertEqual(([(r["comment_id"],r["reply_to"]) for r in rows],error),([("a",""),("b","a")],""))
            for extra in (dict(commentId="c"),dict(hidden=True),dict(photoId=456),dict(parentCommentId="x")):
                rows,error=read(child,**extra)
                self.assertEqual(([v["comment_id"] for v in rows],error),(["a"],"ks_comments_partial"))
            for conflict in (dict(rootCommentId="x"),dict(isDeleted=True),dict(photoId=456),dict(createTime=42)):
                rows,error=read(dict(child,**conflict),photoId=123,rootCommentId="a")
                self.assertEqual(([v["comment_id"] for v in rows],error),(["a"],"ks_comments_partial"))

    def test_scoped_manager_pairs_require_a_same_object_witness(self):
        key="3x0000000000001"
        num="123456789012"
        scope={key}
        valid=dict(ROOT,photoId=int(num),encryptedPhotoId=key,videoId=None,workId="0")
        payload=dict(code=0,data=dict(photoId=num,comments=[valid]))
        stats={}
        verified=set()
        rows,error=reader.parse_page(payload,scope,scope,1,stats=stats,verified_pair=verified)
        self.assertEqual([v["comment_id"] for v in rows],["a"])
        self.assertEqual((error,stats["pairedId"],scope),("",1,{key}))
        for args,blocked in (({},dict(ROOT,photoId=num)),({"reserved":{num}},valid),
                             ({},dict(valid,encryptedPhotoId="3x0000000000002")),
                             ({},dict(valid,workId="unrelated"))):
            report={}
            bad=dict(code=0,comments=[blocked])
            self.assertEqual(reader.parse_page(bad,scope,scope,1,stats=report,**args),([],"ks_comments_scope"))
            self.assertEqual(report["rejected"],"row")
            self.assertNotIn(key,str(report))
            self.assertNotIn(num,str(report))
        self.assertEqual(verified,{key,num})
        second=dict(result=1,comments=[dict(CHILD,photoId=num)])
        self.assertTrue(reader.parse_page(second,scope,scope,1,verified_pair=verified)[0])
        stale=dict(result=1,comments=[dict(valid,photoId=int(num)+1)])
        self.assertFalse(reader.parse_page(stale,scope,scope,1,verified_pair=verified)[0])
        self.assertFalse(reader.parse_page(payload,set(),scope,1)[0])
        conflict=dict(code=0,comments=[valid,dict(valid,photoId=int(num)+1,commentId="b")])
        self.assertFalse(reader.parse_page(conflict,scope,scope,2)[0])
        self.assertFalse(reader.parse_page(dict(code=0,comments=[dict(ROOT,photoId=None)]),set(),scope,1)[0])
        self.assertEqual(reader._ids({"photoId":None}),{"None"})

    def test_empty_requires_confirmed_work_and_zero_terminal_page(self):
        page=dict(result=1,data=dict(photoId="abc",comments=[],total=0,hasMore=False))
        self.assertEqual(reader.parse_page(page,set(),IDS,0),([],""))
        self.assertEqual(reader.parse_page(page,set(),IDS,3),([],"ks_comments_shape"))
        for field in ("photoId","total","hasMore"):
            data=dict(page["data"])
            data.pop(field)
            self.assertTrue(reader.parse_page(dict(result=1,data=data),set(),IDS,0)[1])

    def test_account_feed_requires_exact_photo_on_each_row(self):
        data=dict(success=True,commentList=[ROOT,dict(ROOT,photoId="abc"),dict(CHILD,photoId="xyz")])
        rows,reason=reader.parse_page(data,set(),IDS,1)
        self.assertEqual([r["comment_id"] for r in rows],["a"])
        self.assertEqual(reason,"ks_comments_partial")
        data["commentList"].append(dict(ROOT,photoId=123,content="conflict"))
        self.assertEqual(reader.parse_page(data,set(),IDS,1),([],"ks_comments_scope"))

    def test_chooser_timestamp_is_bound_to_one_work_and_minute(self):
        params=dict(caption="唯一作品标题",ids=["abc"],when="2024-01-0208:00")
        row=dict(photoId="abc",caption="唯一作品 标题",publishTime=1704153641000)
        def stamp(*rows):
            body=dict(result=1,data=dict(photoList=list(rows)))
            return reader._picker_stamp(body,params)
        self.assertEqual(stamp(row),"2024-01-0208:00:41")
        self.assertEqual(stamp(dict(row,photoId="other",caption="另一作品")),"")
        self.assertIs(stamp(dict(row,photoId="other")),False)
        self.assertEqual(stamp(dict(row,photoId="123456789")),"")
        self.assertEqual(stamp(dict(row,publishTime=1704153600)),params["when"])
        sparse=dict(photoId="abc",caption="唯一作品 标题")
        self.assertEqual(stamp(sparse),params["when"])
        self.assertIs(stamp(sparse,sparse),False)
        self.assertIs(stamp(sparse,dict(sparse,photoId="123456789")),False)
        self.assertEqual(stamp(dict(sparse,publishTimestamp=1704153641000)),"2024-01-0208:00:41")
        self.assertIs(stamp(row,row),False)
        for case in (dict(row,publishTime=1704153660),dict(row,workId="other"),
                     dict(row,photoPublishTime=1704153630),dict(row,caption="唯一作品")):
            self.assertIs(stamp(case),False)
        self.assertIsNone(stamp(dict(row,commentId=123,content="另一条评论")))
        self.assertIsNone(reader._picker_stamp(dict(code=5,photos=[row]),params))
        self.assertIsNone(reader._picker_stamp(dict(code=0,photos=[row],items=[row]),params))
        params["when"]=""
        self.assertEqual(stamp(row),"2024-01-0208:00:41")
        self.assertEqual(stamp(dict(row,publishTime=1704153600)),"2024-01-0208:00:00")
        self.assertEqual(stamp(sparse),"")
        for case in (dict(row,publishTime=4102444800),dict(row,publishStatus="scheduled"),
                     dict(row,photoId="another"),dict(row,caption="另一作品")):
            self.assertIs(stamp(case),False)

    def test_local_picker_hint_requires_one_undated_work_owned_by_account(self):
        db=Mock()
        session=Mock(__enter__=Mock(return_value=db),__exit__=Mock(return_value=False))
        statement=Mock()
        modules={"app":Mock(),"app.db":SimpleNamespace(get_session=lambda:session),
                 "app.models":SimpleNamespace(AccountWork=Mock()),
                 "sqlmodel":SimpleNamespace(select=Mock(return_value=statement))}
        local=(3,"完整 测试标题",0)
        with patch.dict("sys.modules",modules):
            for rows in ([],[local,local],[(4,local[1],0)],[(3,local[1],1704153600)],[(3,"短标题",0)],[local]):
                db.exec.return_value.all.return_value=rows
                self.assertEqual(reader._undated_caption(3,{"abc"}),"完整测试标题" if rows==[local] else "")
            modules["app.models"].AccountWork.item_id.in_.assert_called_with(["abc"])

    def test_creator_picker_ignores_default_work_before_verified_selection(self):
        async def run(held=False,chooser=False,visible=None,expected=1,*,batch="",edits=None,prior=None,undated=False,hidden=False):
            selected="123" if visible is None else "3x0000000000001"
            aliases=IDS if visible is None else {selected}
            page=Mock(url="https://cp.kuaishou.com/article/manage/video",frames=[])
            page.wait_for_timeout=AsyncMock()
            page.route=AsyncMock()
            page.unroute=AsyncMock()
            page.get_by_text.return_value.first.is_visible=AsyncMock(return_value=False)
            scrolls=[]
            stamp_checks=[]
            async def evaluate(script,*args):
                if script==reader._PICK:
                    if args[0]["mode"]=="stamp" and undated:
                        self.assertTrue(args[0]["listBound"])
                        stamp_checks.append(1)
                        if chooser=="delayed" and len(stamp_checks)==2:
                            return "2024-01-0208:00"
                        return "2024-01-0208:00" if chooser=="visible" else None
                    if args[0]["mode"]=="diagnose" and undated:
                        return None
                    self.assertEqual(args[0]["mode"],"advance")
                    scrolls.append(1)
                    await choose()
                    return "moved"
                if batch=="inline" and script==reader._VISIBLE_COMMENTS and len(args[0]["items"])==3:
                    return dict(matched=3,issue="",positions=[0,1,2])
                return visible if script==reader._VISIBLE_COMMENTS else dict(work=0,menu=0,expand=0)
            page.evaluate=AsyncMock(side_effect=evaluate)
            def emit(photo,status):
                path={"compound":"getCommentList","versioned":"photoComment/list/v2",
                      "scoped":"comment/listByPhotoId","moderated":"review/comment/list",
                      "namespaced":"comment/getPhotoCommentList","unknown":"comment/opaqueQueryList",
                      "id_conflict":"photoComment/list/v2"}.get(batch,"comment/list")
                url="https://cp.kuaishou.com/rest/creator/"+path
                request=SimpleNamespace(url=url,resource_type="xhr",method="POST",post_data="{}",
                                        post_data_json={"photoId":photo})
                comment=ROOT if visible is None else dict(ROOT,photoId=123456789012,timestamp=1704153677)
                payload=dict(result=1,comments=[comment if photo==selected else CHILD])
                if batch and photo==selected:
                    import json
                    if batch=="ordered":
                        request.post_data_json.update(sortType=1,orderType="desc",lastId=0,subCommentCount=2)
                    if batch=="neutral":
                        request.post_data_json.update(commentId=0,commentCursor="",searchWord="",sortType="TIME_DESC")
                    if batch=="filtered":
                        request.post_data_json["status"]="hidden"
                    if batch=="id_conflict":
                        request.post_data_json["page"]=2
                    request.post_data=json.dumps(request.post_data_json)
                    if batch!="stale":
                        started=next(c.args[1] for c in page.on.call_args_list if c.args[0]=="request")
                        if batch in ("counts","picker_metadata","mixed","foreign_count"):
                            aux=SimpleNamespace(**vars(request))
                            started(aux)
                            metadata=(dict(commentCount=3,photoId=selected) if batch in ("counts","foreign_count") else
                                      dict(photoList=[dict(photoId=selected,caption="完整测试标题")]))
                            if batch=="mixed":
                                metadata["comments"]=[dict(ROOT,photoId=123456789013)]
                            if batch=="foreign_count":
                                metadata["photoId"]="foreign"
                            page.on.call_args.args[1](SimpleNamespace(request=aux,url=url,status=200,
                                json=AsyncMock(return_value=dict(result=1,data=metadata))))
                        started(request)
                        if batch=="overlap":
                            started(SimpleNamespace(**vars(request)))
                    payload.update(hasMore=False,comments=[comment,
                        dict(comment,commentId="b",content="第二条",user={"name":"乙"},timestamp=1704153678),
                        dict(comment,commentId="c",content="第三条",user={"name":"丙"},timestamp=1704153679,**(edits or {}))])
                    if batch=="inline":
                        child=payload["comments"].pop()
                        payload["comments"][0]["replyCount"]=1
                        payload["comments"][1]["replyCount"]=0
                        url2="https://cp.kuaishou.com/rest/comment/reply/list"
                        req=SimpleNamespace(url=url2,resource_type="xhr",method="POST",
                            post_data=json.dumps(dict(photoId=selected,rootCommentId="a")))
                        started(req)
                        child.update(rootCommentId="a",photoId=selected)
                        page.on.call_args.args[1](SimpleNamespace(request=req,url=url2,status=200,
                            json=AsyncMock(return_value=dict(result=1,replyList=[child],hasMore=False))))
                    if batch=="open":
                        payload.pop("hasMore")
                    if batch=="restricted_envelope":
                        payload["isVisible"]=False
                    if batch=="next":
                        payload.update(comments=payload["comments"][:2],nextCursor="another")
                page.on.call_args.args[1](SimpleNamespace(request=request,url=url,status=status,
                    json=AsyncMock(return_value=payload)))
            async def navigate(url,**kwargs):
                self.assertEqual(url,"https://cp.kuaishou.com/article/comment")
                page.url=url
                emit("other",429 if held else 200)
                if undated:
                    # Even a scoped response opened before the picker must
                    # not replace the response for the verified selection.
                    url="https://cp.kuaishou.com/rest/creator/comment/list"
                    request=SimpleNamespace(url=url,resource_type="xhr",method="POST",post_data="{}",
                                            post_data_json={"photoId":selected})
                    payload=dict(result=1,comments=[dict(ROOT,commentId="stale",photoId=selected)])
                    page.on.call_args.args[1](SimpleNamespace(request=request,url=url,status=200,
                        json=AsyncMock(return_value=payload)))
            page.goto=AsyncMock(side_effect=navigate)
            row=Mock(evaluate=AsyncMock(return_value=True),click=AsyncMock(side_effect=lambda **kw:emit(selected,200)))
            async def choose(**kwargs):
                if chooser:
                    url="https://cp.kuaishou.com/rest/creator/comment/photo/list"
                    request=SimpleNamespace(url=url,resource_type="xhr",method="GET")
                    row=dict(photoId=selected,caption="完整测试标题")
                    if chooser=="deep" and len(scrolls)<2:
                        row=dict(photoId="different"+str(len(scrolls)),caption="另外的作品")
                    if chooser=="exact":
                        row["publishTime"]=1704153641
                    data=dict(result=1,photoList=[row])
                    page.on.call_args.args[1](SimpleNamespace(request=request,url=url,status=200,
                        json=AsyncMock(return_value=data)))
            button=Mock(click=AsyncMock(side_effect=choose))
            async def find(script,args):
                if script==reader._REPLY_DISCLOSURE:
                    return Mock(as_element=Mock(return_value=None))
                self.assertEqual(script,reader._PICK)
                if args["mode"]=="row":
                    if chooser=="deep" and len(scrolls)<2:
                        h=Mock()
                        h.as_element.return_value=None
                        return h
                    self.assertEqual(bool(args.get("listBound")),bool(chooser))
                seconds=":41" if chooser=="exact" and args["mode"]=="row" else ""
                self.assertEqual(args["when"],"" if undated and args["mode"]!="row" else "2024-01-0208:00"+seconds)
                handle=Mock()
                handle.as_element.return_value={"active":None,"open":button,"row":row}[args["mode"]]
                return handle
            page.evaluate_handle=AsyncMock(side_effect=find)
            with self.assertLogs(reader.__name__,level="INFO") as captured, patch.object(reader,"_live_number",new=AsyncMock(return_value="7")), \
                    patch.object(reader,"_undated_caption",return_value="完整测试标题") as local, \
                    patch.object(reader,"_prior_roots",return_value=prior) as lookup:
                records,reason=await reader.read_manager_comments(page,"7",aliases,expected,
                    caption="" if hidden else "完整测试标题",published=0 if undated else 1704153600,minute=True,account_id=3)
            if hidden:
                local.assert_called_once_with(3,aliases)
            else:
                local.assert_not_called()
            if chooser=="delayed":
                self.assertEqual(len(stamp_checks),2)
                row.click.assert_awaited_once()
            if undated and chooser not in ("exact","visible","delayed"):
                row.click.assert_not_awaited()
                self.assertEqual((records,reason),([],"ks_comments_entry"))
                return
            if undated:
                self.assertIn("'chooserTime': 1",captured.output[-1])
            if batch:
                if batch=="inline":
                    self.assertEqual(([r["comment_id"] for r in records],reason),(["a","b","c"],""))
                    self.assertEqual(records[-1]["reply_to"],"a")
                    self.assertIn("'replyState': 'inline_verified'",captured.output[-1])
                    self.assertFalse(any(c.args[0]==reader._REPLY_DISCLOSURE for c in page.evaluate_handle.await_args_list))
                elif batch in ("ok","ordered","neutral","counts","picker_metadata","compound","versioned","scoped","namespaced"):
                    lookup.assert_called_once_with(3,selected,"123456789012",["a","b","c"])
                    self.assertIn("'localProof': 'matched'",captured.output[-1])
                    self.assertEqual(([r["comment_id"] for r in records],reason),(["a","b","c"],""))
                    if batch in ("counts","picker_metadata"):
                        self.assertIn("'metadataResponses': 1",captured.output[-1])
                elif batch in ("mixed","foreign_count"):
                    self.assertFalse(records)
                    lookup.assert_not_called()
                else:
                    self.assertEqual(([r["comment_id"] for r in records],reason),(["a","b"],"ks_comments_partial"))
                    if batch=="next":
                        self.assertIn("'replyState': 'more_root_pages'",captured.output[-1])
                    if batch=="unknown":
                        lookup.assert_not_called()
                        self.assertIn("'rootIssue': 'route'",captured.output[-1])
                        self.assertIn("'rootForm': 'comment/other'",captured.output[-1])
                        self.assertNotIn("opaque",captured.output[-1])
                    if batch in ("stale","moderated","id_conflict","filtered","overlap"):
                        lookup.assert_not_called()
                        marker={"stale":"not_tracked","moderated":"route","overlap":"overlap"}.get(batch,"parameters")
                        self.assertIn("'rootIssue': '"+marker+"'",captured.output[-1])
                self.assertNotIn("第三条",captured.output[-1])
                self.assertNotIn(selected,captured.output[-1])
                return
            if expected>1:
                self.assertIn("'replyState': 'no_control'",captured.output[-1])
                self.assertIn("'replyBudgetMs':",captured.output[-1])
            if held:
                button.click.assert_not_awaited()
                self.assertEqual((records,reason),([],"ks_comments_hold"))
            else:
                button.click.assert_awaited_once()
                self.assertEqual(len(scrolls),2 if chooser=="deep" else 0)
                row.click.assert_awaited_once()
                if visible==0:
                    self.assertEqual((records,reason),([],"ks_comments_scope"))
                    return
                self.assertEqual([r["comment_id"] for r in records],["a"])
                self.assertEqual(reason,"ks_comments_partial" if expected>1 else "")
        asyncio.run(run())
        asyncio.run(run(True))
        asyncio.run(run(chooser="exact"))
        asyncio.run(run(chooser="exact",visible=1,undated=True))
        asyncio.run(run(chooser="visible",visible=1,undated=True))
        asyncio.run(run(chooser="delayed",visible=1,undated=True,hidden=True))
        asyncio.run(run(chooser="minute",visible=1,undated=True))
        asyncio.run(run(chooser="exact",visible=1,undated=True,hidden=True))
        asyncio.run(run(chooser="minute",visible=1,undated=True,hidden=True))
        asyncio.run(run(chooser="minute"))
        asyncio.run(run(chooser="minute",visible=1))
        asyncio.run(run(chooser="minute",visible=0))
        asyncio.run(run(chooser="deep",visible=1))
        asyncio.run(run(chooser="deep",visible={"matched":1,"issue":""},expected=2))
        key="3x0000000000001"
        history=[(key,"a","正文","甲",1704153677,""),(key,"b","第二条","乙",1704153678,"")]
        partial=dict(matched=2,issue="body",repeated=0,positions=[0,1],corroborated=[0,1],missingWithId=0)
        def attempt(kind,known=history,visible=partial,**edits):
            asyncio.run(run(chooser="exact",expected=3,visible=visible,batch=kind,prior=known,edits=edits))
        for kind in ("ok","ordered","neutral","counts","picker_metadata","overlap","stale","open","filtered","restricted_envelope",
                     "mixed","foreign_count","compound","versioned","scoped","moderated","id_conflict","namespaced","unknown"):
            attempt(kind)
        attempt("inline",visible=dict(matched=2,issue="",positions=[0,1]))
        attempt("next",visible=dict(matched=2,issue="",positions=[0,1]))
        attempt("ok",known=history+[(key,"c","第三条","丙",1704153679,"")])
        for wrong in (None,history[:1],[history[0]]*2,history+[(key,"c","冲突内容","丙",1704153679,"")]):
            attempt("wrong",known=wrong)
        for index,value in enumerate(("other","x","别的正文","乙",1704153680,"reply")):
            first=list(history[0])
            first[index]=value
            attempt("changed",known=[tuple(first),history[1]])
        for edits in (dict(hidden=True),dict(isDeleted=True),dict(status="blocked"),dict(isVisible=False)):
            attempt("restricted",**edits)
        for state in (dict(corroborated=[0]),dict(corroborated=[0,0]),dict(corroborated=[1,0]),dict(missingWithId=1)):
            attempt("unverified",visible={**partial,**state})

    def test_picker_root_routes_only_admit_cp_comment_lists(self):
        def allowed(path,host="cp.kuaishou.com",method="POST",kind="xhr"):
            return reader._root_route(SimpleNamespace(url="https://"+host+path,method=method,resource_type=kind))
        for suffix in ("comment/list","photo/comment/root/list","getPhotoCommentList","work_comment_list",
                       "comment/query/v2","comment/listByPhotoId","videoComment/page","comments/root/feed",
                       "comment/commentList","comment/getList","comment/getCommentList","comment/getPhotoCommentList",
                       "comment/rootCommentList","comment/queryCommentList/v2","comments/getListByPhotoId"):
            self.assertTrue(allowed("/rest/creator/"+suffix),suffix)
        for suffix in ("history/comment/list","reply/comment/list","comment/deleted/list","moderation/comment/list",
                       "comment/reply/list","photo/list","reviewCommentList","subComment/list","search/comment/list",
                       "comment/send","private/comment/list","comment/list/unknown","comment/../list","otherCommentList",
                       "sub/comment/list","child/comment/list","pending/comment/list","nested/comment/list",
                       "comment/getReplyList","comment/getHiddenCommentList","comment/queryOtherCommentList",
                       "comment/getList/unknown","comment/getSubCommentList","comment/getOrderList"):
            self.assertFalse(allowed("/api/"+suffix),suffix)
        for options in (dict(method="PUT"),dict(kind="document"),dict(host="cp.kuaishou.com.example.invalid")):
            self.assertFalse(allowed("/api/comment/list",**options))

    def test_rejected_root_evidence_reports_only_fixed_categories(self):
        base="https://cp.kuaishou.com/rest/creator/comment/"
        request=SimpleNamespace(url=base+"queryOwnerSensitiveCommentListV29",method="GET",resource_type="xhr")
        self.assertFalse(reader._root_route(request))
        self.assertEqual(reader._root_operation(request),"unmapped/query/comment/list/version")
        self.assertEqual(reader._root_operation(SimpleNamespace(url=base+"getRootCommentList")),"get/root/comment/list")
        key="private-work"
        for fields,want in ((dict(photoId=key,page=1,pageSize=30),""),
                            (dict(photoId=key,page=0,offset="private-cursor"),"cursor/page"),
                            (dict(photoId=key,commentType="private",sortType="private"),"filter/sort"),
                            (dict(photoId=key,sortType=True),"sort"),(dict(photoId=key,sort="blocked"),"sort"),
                            (dict(photoId=key,sortType=1,lastCommentId=15),"cursor"),
                            (dict(photoId=key,commentId="45",sortType="time_desc"),"cursor"),
                            (dict(photoId=key,searchWord="query",commentCursor="later"),"cursor/filter"),
                            (dict(photoId=key,keyword="",commentIdStr=None,sortOrder=""),""),
                            (dict(photoId=key,sortOrder="desc",status="hidden"),"filter"),
                            (dict(photoId=key,secretField="private"),"other"),(dict(photoId="foreign"),"scope")):
            self.assertEqual(reader._first_page_issue(fields,{key}),want)

    def test_public_request_needs_one_rendered_page_before_numeric_rows_are_usable(self):
        key="3x0000000000001"
        number=123456789012
        ids={key}
        params=dict(caption="测试作品完整标题",when="2023-11-1520:00",ids=[key])
        first=dict(ROOT,photoId=number,createTime=1700000000)
        second=dict(CHILD,photoId=number)
        async def run():
            page=Mock(url=reader._MANAGE)
            page.wait_for_timeout=AsyncMock()
            async def confirm(*,rows=None,reserved=frozenset(),state="selected",seen=2,expected=2,
                              listed=False,report=None,chooser_id=1,chooser_title=1,**other):
                page.evaluate=AsyncMock(return_value=seen)
                stats=report if report is not None else {}
                stats.update(picker=state,listId=chooser_id,listTitle=chooser_title)
                if listed:
                    stats.update(videoList=1,scoped=1)
                payload=dict(result=1,commentList=[first,second] if rows is None else rows,**other)
                self.assertFalse(reader.parse_page(payload,ids,ids,expected)[0])
                records=await reader._confirmed_visible(page,params,payload,ids,ids,expected,1699990000,reserved,stats)
                self.assertNotIn(str(number),str(stats))
                self.assertNotIn("正文",str(stats))
                return records
            self.assertEqual([r["comment_id"] for r in await confirm()],["a","b"])
            self.assertEqual(len(await confirm(seen={"matched":2,"issue":"","repeated":1,"emojiRows":0})),2)
            self.assertEqual(await confirm(seen={"matched":1,"issue":"metadata","repeated":1}),[])
            self.assertEqual(await confirm(seen={"matched":2,"issue":"reuse"}),[])
            self.assertEqual(await confirm(seen={"matched":2,"issue":"正文"}),[])
            self.assertEqual(await confirm(seen=1),[])
            self.assertEqual(await confirm(seen=-1),[])
            self.assertEqual(await confirm(state="open"),[])
            self.assertEqual(await confirm(reserved={str(number)}),[])
            self.assertEqual(await confirm(rows=[first,dict(second,photoId=number+1)]),[])
            self.assertEqual(await confirm(rows=[first,dict(second,workId="other")]),[])
            self.assertEqual(await confirm(rows=[first,dict(second,photoId=None)]),[])
            self.assertEqual(await confirm(rows=[first,dict(second,createTime=1)]),[])
            self.assertEqual(await confirm(hasMore=True),[])
            self.assertEqual(await confirm(expected=3),[])
            report={}
            self.assertEqual(len(await confirm(expected=None,totalCount=2,report=report)),2)
            self.assertEqual(report["countSource"],"response")
            for opts,why in ((dict(expected=None),"count"),(dict(expected=None,totalCount=2,total=3),"count"),
                             (dict(expected=0),"count"),(dict(chooser_id=0),"chooser"),(dict(chooser_title=0),"chooser")):
                report={}
                self.assertEqual(await confirm(**opts,report=report),[],opts)
                self.assertEqual(report["selectionIssue"],why)
            proof={"matched":2,"issue":""}
            short=dict(listed=True,expected=3,seen=proof)
            self.assertEqual(len(await confirm(**short,totalCount=3)),2)
            thread=dict(first,subCommentList=[dict(CHILD,photoId=number,rootCommentId="a")])
            proof3={"matched":3,"issue":""}
            roots=[thread,dict(second,commentId="c",content="第三条")]
            case={}
            accepted=await confirm(listed=True,expected=3,rows=roots,seen=proof3,report=case)
            self.assertEqual([r["reply_to"] for r in accepted],["","a",""])
            self.assertEqual(case["childListRows"],1)
            folded=dict(matched=2,issue="body",positions=[0,2],repeated=0,missingWithId=0)
            case={}
            accepted=await confirm(listed=True,expected=3,rows=roots,seen=folded,report=case)
            self.assertEqual([r["comment_id"] for r in accepted],["a","c"])
            self.assertEqual((case["proof"],case["counterGap"]),("roots_only",1))
            for invalid in (dict(positions=[0,1]),dict(missingWithId=1),dict(issue="metadata")):
                self.assertFalse(await confirm(listed=True,expected=3,rows=roots,seen={**folded,**invalid}))
            case={}
            self.assertEqual(len(await confirm(**short,rows=[dict(first,replyCount=1),second],report=case)),2)
            self.assertEqual(case["childHint"],"positive")
            self.assertEqual(case["childShape"],"count_only")
            case={}
            extra=dict(first,replyCount=1,privateChildField={"private":"private"})
            self.assertEqual(len(await confirm(**short,rows=[extra,second],report=case)),2)
            self.assertEqual(case["childShape"],"object")
            self.assertNotIn("private",str(case))
            self.assertEqual(len(await confirm(listed=True,expected=100,seen=proof)),2)
            for change in (dict(listed=False),dict(state="current"),dict(hasMore=True),
                           dict(seen={"matched":1,"issue":"body"}),dict(seen={"matched":2,"issue":"reuse"}),
                           dict(rows=[first,first]),dict(rows=[first,dict(second,photoId=number+1)]),
                           dict(rows=[first,dict(second,replyList=[{}])]),dict(reserved={str(number)})):
                self.assertEqual(await confirm(**{**short,**change}),[],change)
            third=dict(first,commentId="c",content="第三行")
            visible={"matched":2,"issue":"body","positions":[1,2],"repeated":0}
            summary={}
            await confirm(listed=True,expected=3,rows=[first,second,third],report=summary,
                          seen=dict(visible,inlineActions=1,missingWithId=1,missingWithToken=0,debug="正文"))
            self.assertEqual([summary.get(k) for k in ("inlineActions","missingWithId","missingWithToken")],[1,1,0])
            self.assertNotIn("debug",summary)
            async def subset(**edits):
                return await confirm(listed=True,expected=3,rows=[first,second,third],seen={**visible,**edits})
            self.assertEqual([r["comment_id"] for r in await subset()],["b","c"])
            for extra in (dict(positions=[1,1]),dict(positions=[2,1]),dict(positions=[1,3]),
                          dict(positions=[True,2]),dict(positions=[1],matched=1),dict(repeated=1),
                          dict(issue="reuse"),dict(issue="metadata"),dict(issue="ambiguous")):
                self.assertEqual(await subset(**extra),[],extra)
            page.url="https://cp.kuaishou.com/article/manage"
            self.assertEqual(await confirm(),[])
        asyncio.run(run())

    def test_inline_creator_reply_needs_exact_parent_terminal_response_and_rendered_body(self):
        async def check():
            key="3x0000000000001"
            page=Mock(url=reader._MANAGE)
            page.evaluate=AsyncMock(return_value=dict(matched=2,positions=[0,1],issue=""))
            fields=dict(photoId=key,rootCommentId="a")
            request=SimpleNamespace(url="https://cp.kuaishou.com/rest/comment/reply/list")
            reply=dict(CHILD,photoId=key,rootCommentId="a",user={"name":"用户"})
            async def run(child=reply,more=False,req=fields):
                response=SimpleNamespace(url=request.url,request=request,status=200,
                    json=AsyncMock(return_value=dict(result=1,replyList=[child],hasMore=more)))
                return await reader._inline_replies(page,{},[reader._record(ROOT)],{"123456789012"},
                    {key},[dict(ROOT,replyCount=1)],[(response,req)],{})
            rows,done=await run()
            self.assertTrue(done)
            self.assertEqual([(r["comment_id"],r["reply_to"]) for r in rows],[("b","a")])
            for edits in (dict(photoId="other"),dict(rootCommentId="other"),dict(hidden=True),
                          dict(createTime=1699999999),dict(commentId="a")):
                self.assertEqual(await run(dict(reply,**edits)),([],False))
            self.assertEqual(await run(more=True),([],False))
            self.assertEqual(await run(req=dict(fields,rootCommentId="foreign")),([],False))
            page.evaluate.return_value=dict(matched=1,positions=[0],issue="body")
            self.assertEqual(await run(),([],False))
            page.evaluate_handle.assert_not_called()
        asyncio.run(check())

    def test_disclosed_replies_require_work_parent_record_and_unambiguous_request(self):
        key="3x0000000000001"
        root="a"
        number="123456789012"
        req=dict(photoId=key,rootCommentId=root)
        child=dict(CHILD,photoId=key,rootCommentId=root)
        payload=dict(result=1,data=dict(replyList=[child],hasMore=False))
        def parse(body=payload,request=req):
            return reader._native_replies(body,request,root,{key},{number},1699990000)
        rows,terminal=parse()
        self.assertTrue(terminal)
        self.assertEqual([(r["comment_id"],r["reply_to"],r["text"]) for r in rows],[("b","a","回复")])
        self.assertFalse(parse(dict(result=1,data=dict(replyList=[child])))[1])
        wrapped=dict(result=1,replyList=[dict(photoId=key,rootCommentId=root,comment=CHILD)])
        self.assertEqual(parse(wrapped)[0],rows)
        for bad in (dict(CHILD,photoId="foreign"),dict(CHILD,rootCommentId="foreign")):
            self.assertEqual(parse(dict(result=1,replyList=[dict(photoId=key,rootCommentId=root,comment=bad)])),([],False))
        self.assertFalse(parse(dict(result=1,data=dict(replyList=[child],hasMore=False,total=2)))[1])
        self.assertFalse(parse(dict(result=1,data=dict(replyList=[child],hasMore=False,nextCursor="more")))[1])
        for restricted in (dict(child,hidden=True),dict(comment=dict(child,isDeleted=True)),
                           dict(child,status="moderated")):
            self.assertEqual(parse(dict(result=1,replyList=[restricted])),([],False))
        bare=dict(CHILD,rootCommentId=root)
        for key_name in ("replyList","replies","subComment"):
            needed=set()
            rows2,_=reader._native_replies(dict(result=1,**{key_name:[bare]}),req,root,{key},{number},
                                            1699990000,require_dom_ids=needed)
            self.assertEqual(([r["comment_id"] for r in rows2],needed),(["b"],{"b"}))
        for bad in (dict(result=1,list=[bare]),dict(result=1,replyList=[dict(bare,photoId=number)]),
                    dict(result=1,replyList=[dict(bare,photoId=None)]),
                    dict(result=1,replyList=[dict(bare,rootCommentId="other")]),dict(result=1,hidden=True,replyList=[bare])):
            needed=set()
            self.assertEqual(reader._native_replies(bad,req,root,{key},{number},1699990000,require_dom_ids=needed),([],False))
            self.assertEqual(needed,set())
        self.assertTrue(reader._all_replies_accounted([dict(ROOT,replyCount=1),dict(CHILD,replyCount=0)],rows))
        self.assertFalse(reader._all_replies_accounted([dict(ROOT,replyCount=1),dict(CHILD,replyCount=1)],rows))
        self.assertFalse(reader._all_replies_accounted([ROOT,CHILD],rows))
        for row in (dict(child,photoId=number),dict(child,photoId="other"),dict(child,rootCommentId="other"),
                    dict(child,rootCommentId=None),dict(child,content=""),dict(child,createTime=1)):
            self.assertEqual(parse(dict(result=1,data=dict(replyList=[row]))),([],False))
        for request in (dict(req,photoId=number),dict(req,parentCommentId="other"),dict(req,reply_to="other")):
            self.assertEqual(parse(request=request),([],False))
        self.assertEqual(parse(dict(payload,rootCommentId="other")),([],False))
        self.assertEqual(parse(dict(result=1,data=dict(replyList=[child,child]))),([],False))
        url="https://cp.kuaishou.com/rest/creator/comment/reply/list"
        def fields(query,body):
            return reader._reply_fields(SimpleNamespace(method="POST",url=url+query,post_data=body))
        self.assertEqual(fields("?photoId=x",'{"rootCommentId":"a"}'),dict(photoId="x",rootCommentId="a"))
        self.assertEqual(fields("",'{"data":{"photoId":"x","rootCommentId":"a"}}'),dict(photoId="x",rootCommentId="a"))
        for query,body in (("?photoId=x&photoId=x",""),("?photoId=x",'{"photoId":"y"}'),
                           ("",'{"photoId":"x","photoId":"y"}'),("",'{"params":{"photoId":"y"}}')):
            self.assertEqual(fields(query,body),{})

    def test_disclosure_waits_only_for_reported_children_without_retrying_clicks(self):
        async def run(hint,late,kind,*,final_control=False):
            stats={"childHint":hint}
            empty=Mock(as_element=Mock(return_value=None),dispose=AsyncMock())
            changed=Mock(evaluate=AsyncMock(return_value=None),click=AsyncMock())
            second=Mock(as_element=Mock(return_value=changed)) if late else empty
            final=Mock(as_element=Mock(return_value=changed)) if final_control else empty
            page=Mock(evaluate_handle=AsyncMock(side_effect=[empty,second,final]),wait_for_timeout=AsyncMock(),
                      evaluate=AsyncMock(return_value=kind))
            self.assertEqual(await reader._expand_confirmed_replies(page,{},[dict(comment_id="a")],
                       {"123456789012"},{"key"},1699990000,stats),([],False))
            changed.click.assert_not_awaited()
            self.assertEqual(page.evaluate_handle.await_count,1+int(hint=="positive")+int(kind=="late"))
            self.assertEqual(page.wait_for_timeout.await_count,int(hint=="positive"))
            self.assertEqual(stats["replyState"],"control_changed" if late or final_control else "no_control")
            category=kind.get("kind") if isinstance(kind,dict) else kind
            self.assertEqual(stats.get("replyControl"),category if category in ("row_label","late","multiple","absent") else None)
            if isinstance(kind,dict):
                self.assertNotIn("user-content",str(stats))
                if kind.get("layout")=="no_keyed_root":
                    self.assertEqual((stats["replyLayout"],stats["replyKeyed"]),("no_keyed_root",0))
        asyncio.run(run("positive",True,None))
        asyncio.run(run("positive",False,"row_label"))
        asyncio.run(run("positive",False,"multiple"))
        asyncio.run(run("positive",False,dict(kind="absent",layout="no_keyed_root",keyed=0,extra="user-content")))
        asyncio.run(run("positive",False,dict(kind="absent",layout="user-content",keyed=100)))
        asyncio.run(run("positive",False,"late"))
        asyncio.run(run("positive",False,"late",final_control=True))
        asyncio.run(run("positive",False,"private"))
        asyncio.run(run("none",False,None))

    def test_disclosure_rechecks_visible_reply_after_the_click(self):
        key="3x0000000000001"
        root="a"
        proof=dict(root=root,id="kr1")
        async def run(visible,noise=False,hold=0,delayed=False,unlabelled=False,last_moment=False):
            events={}
            stats={}
            page=Mock(url=reader._MANAGE)
            page.on=events.__setitem__
            page.remove_listener=lambda event,listener: events.pop(event)
            page.wait_for_timeout=AsyncMock()
            page.evaluate=AsyncMock(side_effect=lambda script,arg:
                                    "late" if script==reader._REPLY_DISCLOSURE and arg.get("measure") else visible)
            url="https://cp.kuaishou.com/rest/creator/"+("reply/list" if noise or hold else "comment/reply/list")+"?photoId="+key+"&rootCommentId="+root
            req=SimpleNamespace(url=url,resource_type="xhr",method="GET")
            payload=dict(result=1,data=dict(replyList=[dict(CHILD,photoId=key,rootCommentId=root)],hasMore=False))
            if unlabelled:
                del payload["data"]["replyList"][0]["photoId"]
            async def click(**kw):
                def emit(request,status,body):
                    events["request"](request)
                    events["response"](SimpleNamespace(request=request,url=request.url,status=status,json=body))
                if noise or hold:
                    foreign=SimpleNamespace(url=url.replace("rootCommentId=a","rootCommentId=other"),resource_type="xhr",method="GET")
                    for _ in range(5):
                        emit(foreign,hold or 500,AsyncMock(side_effect=ValueError()))
                    if not hold:
                        emit(req,502,AsyncMock(side_effect=ValueError()))
                        emit(req,200,AsyncMock(side_effect=ValueError()))
                        emit(req,200,AsyncMock(return_value=dict(code=999)))
                events["request"](req)
                good=SimpleNamespace(request=req,url=url,status=200,json=AsyncMock(return_value=payload))
                if delayed:
                    asyncio.get_running_loop().call_later(.72,events["response"],good)
                else:
                    events["response"](good)
            button=Mock(click=AsyncMock(side_effect=click),evaluate=AsyncMock(return_value=proof))
            missing=Mock(as_element=Mock(return_value=None),dispose=AsyncMock())
            stats["childHint"]="positive"
            snapshots=[missing,missing] if last_moment else [missing]
            page.evaluate_handle=AsyncMock(side_effect=[*snapshots,Mock(as_element=Mock(return_value=button))])
            rows,end=await asyncio.wait_for(reader._expand_confirmed_replies(page,{"ids":[key]},[dict(comment_id=root)],
                                                   {"123456789012"},{key},1699990000,stats),timeout=1.65)
            self.assertEqual(events,{})
            button.evaluate.assert_awaited_once()
            button.click.assert_awaited_once()
            if last_moment:
                page.wait_for_timeout.assert_awaited_once_with(240)
                self.assertEqual(stats["replyControl"],"late")
                self.assertEqual(page.evaluate_handle.await_count,3)
            if hold:
                page.evaluate.assert_not_awaited()
                self.assertEqual(stats["replyStop"],"login" if hold==401 else "hold")
            else:
                self.assertEqual(page.evaluate.await_args.args[1]["replyPanel"],proof)
                self.assertEqual(bool(page.evaluate.await_args.args[1]["items"][0].get("requireId")),unlabelled)
            if noise:
                self.assertEqual([stats[k] for k in ("replyRequests","replyResponses","replyHttp","replyInvalidJson","replyRejected")],[4,4,1,1,1])
                self.assertEqual(stats["replyState"],"verified")
                self.assertNotIn(key,str(stats))
            return [r["comment_id"] for r in rows],end
        self.assertEqual(asyncio.run(run(dict(issue="",matched=1,positions=[0]))),(["b"],True))
        self.assertEqual(asyncio.run(run(dict(issue="",matched=1,positions=[0]),last_moment=True)),(["b"],True))
        self.assertEqual(asyncio.run(run(dict(issue="body",matched=0,positions=[]))),([],False))
        self.assertEqual(asyncio.run(run(dict(issue="",matched=1,positions=[0]),noise=True)),(["b"],True))
        self.assertEqual(asyncio.run(run(dict(issue="",matched=1,positions=[0]),delayed=True)),(["b"],True))
        self.assertEqual(asyncio.run(run(dict(issue="",matched=1,positions=[0]),unlabelled=True)),(["b"],True))
        self.assertEqual(asyncio.run(run(dict(issue="metadata",matched=0,positions=[]),unlabelled=True)),([],False))
        for code in (401,403,429,461,471):
            self.assertEqual(asyncio.run(run(None,hold=code)),([],False))
        req=SimpleNamespace(method="GET",resource_type="xhr")
        for path in ("/rest/creator/reply/send","/api/reply/delete","/api/search/reply/list","/rest/creator/reply"):
            self.assertFalse(reader._response(SimpleNamespace(url="https://cp.kuaishou.com"+path,request=req),replies=True))

    def test_read_through_manager_stops_on_session_change_and_hold(self):
        async def run(final,code=200,entry=True,multi=False,lazy=False):
            page=Mock(url="https://cp.kuaishou.com/article/manage/video")
            page.frames=[]
            page.wait_for_timeout=AsyncMock()
            page.route=AsyncMock()
            page.unroute=AsyncMock()
            page.get_by_text.return_value.first.is_visible=AsyncMock(return_value=False)
            request=SimpleNamespace(resource_type="xhr",method="POST",post_data="{}",post_data_json={"photoId":"123"},
                                    url="https://cp.kuaishou.com/rest/creator/comment/list")
            response=SimpleNamespace(url=request.url,request=request,status=code,
                                     json=AsyncMock(return_value=dict(result=1,comments=[ROOT])))
            for u in ("https://www.kuaishou.com/rest/comment/list","https://cp.kuaishou.com/rest/comment/delete"):
                self.assertFalse(reader._response(SimpleNamespace(url=u,request=request)))
            async def click(timeout):
                if multi:
                    paging=dict(nextCursor="next",hasMore=False) if multi=="cursor" else dict(hasMore=True)
                    response.json=AsyncMock(side_effect=[dict(result=1,comments=[ROOT],**paging),
                                                         dict(result=1,comments=[CHILD],hasMore=False)])
                    page.on.call_args.args[1](response)
                page.on.call_args.args[1](response)
            node=Mock(click=AsyncMock(side_effect=click),is_visible=AsyncMock(return_value=True))
            empty=dict(work=0,menu=0,expand=0,observed=0,conflicts=0,rows=10,linked=0,mentions=0)
            page.evaluate=AsyncMock(side_effect=[empty,dict(empty,hover=1),dict(empty,work=1)] if lazy else
                                        [empty,dict(empty,work=int(entry)),empty])
            node.hover=AsyncMock()
            handle=Mock()
            handle.as_element.return_value=node if entry else None
            page.evaluate_handle=AsyncMock(return_value=handle)
            checks=["7"]*(4 if lazy else 3)+[final,final]
            with patch.object(reader,"_live_number",new=AsyncMock(side_effect=checks)):
                result=await reader.read_manager_comments(page,"7",IDS,2 if multi else 1,
                                                          cover="https://example.invalid/cover?v=1",title="完整标题")
            self.assertTrue(all(c.args[1].get("cover")=="https://example.invalid/cover?v=1" and
                                c.args[1].get("title")=="完整标题" for c in page.evaluate.await_args_list
                                if c.args[0]==reader._ENTRY))
            page.wait_for_timeout.assert_any_await(550)
            if lazy:
                node.hover.assert_awaited_once()
                self.assertEqual(page.evaluate.call_count,3)
                page.wait_for_timeout.assert_any_await(1100)
            else:
                node.hover.assert_not_awaited()
            if not entry:
                node.click.assert_not_awaited()
            else:
                node.click.assert_awaited_once()
                page.remove_listener.assert_called_once()
            return result
        self.assertEqual(asyncio.run(run("7"))[0][0]["comment_id"],"a")
        self.assertEqual(asyncio.run(run("7",lazy=True))[0][0]["comment_id"],"a")
        for paging in (True,"cursor"):
            all_rows,reason=asyncio.run(run("7",multi=paging))
            self.assertFalse(reason)
            self.assertEqual([r["comment_id"] for r in all_rows],["a","b"])
        self.assertEqual(asyncio.run(run("8")),([],"ks_comments_login"))
        self.assertEqual(asyncio.run(run("7",429)),([],"ks_comments_hold"))
        self.assertEqual(asyncio.run(run("7",entry=False)),([],"ks_comments_entry"))
