let commentsPending=false,commentsBusy=false,commentsGeneration=0;
const commentStates={waiting:"待检查",collected:"已收取",partial:"部分收取，评论或回复未收全",deferred:"平台暂缓",uncertain:"结果待确认",unverified:"未核实评论，稍后重试",failed:"收取失败",busy:"正在收取",unavailable:"后台未连接"};
function commentWorkLink(w){const id=encodeURIComponent(w.item_id);if(w.platform==="kuaishou")return "https://cp.kuaishou.com/article/manage/video";if(w.platform==="shipinhao")return "https://channels.weixin.qq.com/platform/comment?objectId="+id;if(w.platform==="douyin")return "https://www.douyin.com/video/"+id;if(w.platform==="xhs")return "https://www.xiaohongshu.com/explore/"+id;return "";}
function commentLink(w){const a=el("a",w.platform==="kuaishou"?"创作者作品管理":"打开作品 / 回复");a.href=commentWorkLink(w);a.target="_blank";a.rel="noopener noreferrer";return a;}
const commentClock=new Intl.DateTimeFormat("zh-CN",{timeZone:"Asia/Shanghai",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"});
function commentTime(value){return Number.isFinite(value)&&value>0?commentClock.format(new Date(value*1000)):"—";}
const commentHandling={pending:"待处理",handled:"已处理",history:"历史"};
let commentSummaryPending=false,commentOffset=0;
async function commentSummaryRefresh(){
 if(commentSummaryPending)return;commentSummaryPending=true;
 try{const data=await request("/api/comment-inbox/summary");const badge=$("comment-nav-pending");const n=data.available&&Number.isInteger(data.pending)?Math.max(0,data.pending):0;setChanged(badge,"textContent",n>999?"999+":String(n));setChanged(badge,"hidden",n===0);}
 catch(_){}finally{commentSummaryPending=false;}
}
setInterval(()=>{if(!document.hidden)commentSummaryRefresh();},30000);
setInterval(()=>{if(visibleView("view-comments-view")&&!commentOffset&&!commentDraftTarget&&!$("comment-search").value&&!$("comment-rows").contains(document.activeElement))commentsLoad();},10000);
window.addEventListener("online",commentSummaryRefresh);

// Reuse the mobile message layout without duplicating markup or button handlers.
function styleMessageRow(row,fields){
 row.classList.add("comment-entry");
 fields.forEach((field,i)=>row.cells[i].classList.add("comment-"+field));
 return row;
}
// Reuse the current DOM on unchanged polls. Keep comment and work
// snapshots separate so a new work deadline cannot replace reply controls.
const commentSnapshots=new WeakMap();
function renderCommentRows(box,rows){
  const snapshot=JSON.stringify(rows);
  if(snapshot===commentSnapshots.get(box)&&box.firstChild)return;
  commentSnapshots.delete(box);
  box.replaceChildren();
  for(const c of rows){
   const when=c.platform==="shipinhao"&&!c.comment_time?"时间未核实":commentTime(c.comment_time);
   const row=tr(box,[c.text||"非文本评论",c.user_nickname||"未知评论人",(platforms[c.platform]||c.platform)+" / "+c.account_name,(c.title||c.item_id).slice(0,100),when,(c.event_id?"互动通知 · ":"")+(c.deleted_origin?"已删除 · ":"")+(commentHandling[c.status]||"历史")+(c.has_draft&&c.status!=="handled"?" · 有草稿":""),""]);
   styleMessageRow(row,["content","author","account","work","time","status-cell","actions"]);
   const mark=el("button",c.status==="handled"?"取消已处理":"标记已处理");mark.type="button";mark.onclick=()=>commentMark(c,c.status!=="handled");const reply=el("button",c.has_draft?"继续回复":"回复");reply.type="button";reply.onclick=()=>openCommentDraft(c);if(!c.deleted_origin&&c.comment_id&&c.platform!=="kuaishou")row.lastElementChild.append(reply);
   row.lastElementChild.append(mark);
   if(c.event_id){row.lastElementChild.append(commentLink(c));continue;}
   if(c.deleted_origin!=="platform"){
    const review=el("button",c.deleted_origin?"撤销删除标记":"标为已删除");
    review.type="button";review.onclick=()=>{if(c.deleted_origin||confirm("已在平台核实评论删除？仅更改本地标记。"))commentReview("deleted",{work_id:c.work_id,comment_id:c.comment_id,deleted:!c.deleted_origin});};
    row.lastElementChild.append(review);
   }
  }
  if(!rows.length){const row=tr(box,["暂无匹配评论"]);row.firstElementChild.colSpan=7;row.firstElementChild.classList.add("empty-state");}
  commentSnapshots.set(box,snapshot);
}
function renderCommentWorks(works,list){
  const now=Date.now()/1000;
  const snapshot=JSON.stringify([list,list.map(w=>w.next_due>now)]);
  if(snapshot===commentSnapshots.get(works)&&works.childElementCount===list.length)return;
  commentSnapshots.delete(works);
  works.replaceChildren();
  for(const w of list){
   const compared=Number.isInteger(w.local_comment_count)&&["partial","collected"].includes(w.scan_state);
   const gap=compared&&w.local_comment_count!==w.comment_count;
   const counts=compared?"平台 "+fmt(w.comment_count)+" · 本地 "+fmt(w.local_comment_count):fmt(w.comment_count);
   let state=gap&&w.scan_state==="collected"?"已检查，数量差异待核对":(commentStates[w.scan_state]||"待检查");
   const waiting=w.next_due>now;
   if(waiting&&["partial","deferred","unverified","retry_later","interrupted"].includes(w.scan_state)){
    state+=" · 最早重试 "+commentTime(Math.ceil(w.next_due))+"（北京时间）";
   }
   const row=tr(works,[(platforms[w.platform]||w.platform)+" / "+w.account_name,(w.title||w.item_id).slice(0,100),counts,state+(w.count_changed?" · 评论数变化":""),""]);
   const sync=el("button","同步评论");sync.type="button";sync.disabled=waiting;sync.onclick=()=>commentSync(w.work_id);row.lastElementChild.append(sync,commentLink(w));
  }
  commentSnapshots.set(works,snapshot);
}
async function commentsLoad(){
 if(commentsPending||commentsBusy)return;
 const platform=$("comment-platform").value,account=$("comment-account").value,filter=$("comment-state").value,search=$("comment-search").value,offset=commentOffset,seq=++commentsGeneration;
 commentsPending=true;
 const current=()=>platform===$("comment-platform").value&&account===$("comment-account").value&&filter===$("comment-state").value&&search===$("comment-search").value&&offset===commentOffset;
 try{
  const data=await request("/api/comment-inbox?"+new URLSearchParams({platform,account,status:filter,search,offset:String(offset)}));
  if(seq!==commentsGeneration||!current())return;
  const accounts=(data.accounts||[]).map(a=>[(platforms[a.platform]||a.platform)+" · "+a.name,String(a.id)]);
  syncSelectOptions($("comment-account"),[["全部账号",""],...accounts]);
  if(account!==$("comment-account").value)return;
  $("comment-auto").checked=!!data.enabled;$("comment-auto").disabled=!data.available;
  const box=$("comment-rows"),works=$("comment-works");
  const rows=data.comments||[];
  const items=rows.filter(c=>!c.event_id&&c.status!=="handled").map(({platform,account_id,item_id,work_id,comment_id})=>({platform,account_id,item_id,work_id,comment_id}));
  const events=rows.filter(c=>c.event_id&&c.status!=="handled").map(({platform,account_id,event_id})=>({platform,account_id,event_id}));
  const total=items.length+events.length;
  $("comment-handle-page").disabled=!total;
  $("comment-handle-page").onclick=()=>{
   if(!current()||commentsPending||commentsBusy||!confirm("将本页 "+total+" 条未处理评论标记为已处理？"))return;
   commentReview("handle-page",{items},events);
  };
  if(!rows.length&&offset>0){commentOffset=Math.max(0,offset-200);return;}
  $("comment-prev").disabled=offset===0;$("comment-next").disabled=!data.has_more;
  $("comment-page").textContent="第"+(Math.floor(offset/200)+1)+"页";
  renderCommentRows(box,rows);
  renderCommentWorks(works,data.works||[]);
  const pending=(data.comments||[]).filter(c=>c.status==="pending").length;
  $("comment-status").textContent=data.available?"本页 "+rows.length+" 条评论 · "+pending+" 条待处理 · "+data.works.length+" 个候选作品":"等待本地作品数据";
  const expired=(data.accounts||[]).filter(a=>a.status==="invalid"&&(!account||String(a.id)===account));
  if(expired.length)$("comment-status").textContent+=" · "+expired.map(a=>(platforms[a.platform]||a.platform)+"「"+a.name+"」").join("、")+"登录失效，请在账号管理重新登录。已有评论保留。";
  if(rows.some(c=>c.platform==="shipinhao"&&!c.comment_time))$("comment-status").textContent+=" · 缺少发布时间的视频号评论归入历史，不计入新消息。";
  if(platform==="kuaishou")$("comment-status").textContent+=" · 作品评论数来自创作者平台，列表仅显示已核实的本地评论正文。";
 }catch(e){if(current())$("comment-status").textContent="读取失败："+e.message;}
 finally{commentsPending=false;if(!current()&&visibleView("view-comments-view"))commentsLoad();}
}
let commentDraftTarget=null,commentDraftBusy=false,commentDraftSeq=0;
const commentReplyKeys=new Set();
function replyTargetKey(t){return JSON.stringify([t.platform,t.account_id,t.item_id,t.comment_id]);}
function displayReplyStatus(t,status){
 const button=$("comment-draft-send"),key=replyTargetKey(t);
 if(status==="done"||status==="uncertain")commentReplyKeys.add(key);
 button.hidden=!canSendExactComment(t)||status==="done";
 button.textContent=commentReplyKeys.has(key)?"查询发送结果":"发送回复";
 $("comment-draft-status").textContent=status==="done"?"已确认发送成功。":commentReplyKeys.has(key)?"暂未确认发送结果，请核对平台。查询不会重新发送。":canSendExactComment(t)?"精确回复仅支持已配置 API 通道，请核对账号及评论。":"请核对平台登录账号及对应评论，再手动发送回复。";
}
function canSendExactComment(t){
 if(!t||t.event_id)return false;
 const pattern=t.platform==="douyin"?/^[1-9][0-9]{0,31}$/:t.platform==="xhs"?/^[a-f0-9]{24}$/:null;
 return !!pattern&&pattern.test(t.item_id)&&pattern.test(t.comment_id);
}
function commentDraftControls(busy){commentDraftBusy=busy;for(const id of ["comment-draft-content","comment-draft-close","comment-draft-save","comment-draft-copy","comment-draft-send","comment-draft-done"])$(id).disabled=busy;}
function commentDraftRequest(c,content){
 const native=!!c.event_id;
 const payload=native?{platform:c.platform,account_id:c.account_id,event_id:c.event_id}:{work_id:c.work_id,comment_id:c.comment_id};
 if(content!==undefined)payload.content=content;
 return postJSON(native?"/api/interaction-inbox/draft":"/api/comment-inbox/draft",payload);
}
async function openCommentDraft(c){
 if(commentDraftBusy)return;
 if(commentDraftTarget&&$("comment-draft-content").value!==commentDraftTarget.saved&&!confirm("当前草稿有未保存修改，切换评论？"))return;
 const seq=++commentDraftSeq;commentDraftControls(true);
 try{
  const result=await commentDraftRequest(c);
  if(seq!==commentDraftSeq)return;
  const t=result.target;commentDraftTarget={...t,saved:result.draft};if(c.event_id)go("comments-view");$("comment-reply-panel").hidden=false;
  const target=$("comment-draft-target");
  target.replaceChildren(el("strong",t.text||"非文本评论"),el("span",(t.user_nickname||"未知评论人")+" · "+(platforms[t.platform]||t.platform)+" / "+t.account_name+" · "+(t.title||t.item_id)));
  target.firstElementChild.classList.add("comment-draft-text");
  target.lastElementChild.classList.add("comment-draft-meta");
  $("comment-draft-content").value=result.draft;$("comment-draft-open").href=commentWorkLink(t);
  displayReplyStatus(t,result.reply_status);
  $("comment-reply-panel").scrollIntoView({block:"nearest"});
 }catch(e){$(c.event_id?"interaction-status":"comment-status").textContent="打开回复失败："+e.message;}
 finally{commentDraftControls(false);}
}
async function saveCommentDraft(){
 if(!commentDraftTarget||commentDraftBusy)return false;
 const t=commentDraftTarget,content=$("comment-draft-content").value;commentDraftControls(true);
 try{const result=await commentDraftRequest(t,content);t.saved=result.draft;$("comment-draft-status").textContent="草稿已保存（尚未发送）";await commentsLoad();return true;}
 catch(e){$("comment-draft-status").textContent="保存失败："+e.message;return false;}
 finally{commentDraftControls(false);}
}
$("comment-draft-close").onclick=()=>{if(commentDraftTarget&&$("comment-draft-content").value!==commentDraftTarget.saved&&!confirm("关闭未保存的草稿？"))return;commentDraftTarget=null;$("comment-reply-panel").hidden=true;};
$("comment-draft-save").onclick=saveCommentDraft;
$("comment-draft-copy").onclick=async()=>{const content=$("comment-draft-content").value;if(!content.trim())return;try{await navigator.clipboard.writeText(content);$("comment-draft-status").textContent="已复制，请到平台粘贴回复。";}catch(_){$("comment-draft-content").focus();$("comment-draft-content").select();$("comment-draft-status").textContent="请使用系统复制快捷键。";}};
$("comment-draft-send").onclick=async()=>{
 const t=commentDraftTarget;
 if(commentDraftBusy||!canSendExactComment(t))return;
 const key=replyTargetKey(t);
 if(commentReplyKeys.has(key)){
  commentDraftControls(true);
  try{
   const check=await commentDraftRequest(t);
   if(replyTargetKey(check.target)!==key)throw Error("评论归属已变化");
   displayReplyStatus(t,check.reply_status);
  }catch(e){$("comment-draft-status").textContent="查询失败："+e.message;}
  finally{commentDraftControls(false);}
  return;
 }
 const content=$("comment-draft-content").value.trim();
 if(!content||Array.from(content).length>500){$("comment-draft-status").textContent="请输入1至500字符。";return;}
 if(!confirm("确认使用 "+t.account_name+" 回复该条"+platforms[t.platform]+"评论？"))return;
 const receipt={id:newSubmissionKey()};
 commentReplyKeys.add(key);
 displayReplyStatus(t,"uncertain");
 commentDraftControls(true);
 $("comment-draft-status").textContent="正在提交并核对结果…";
 try{
  const result=await postJSON("/api/comment-inbox/send",{work_id:t.work_id,comment_id:t.comment_id,content,submission_id:receipt.id});
  if(result.status==="done"){displayReplyStatus(t,"done");$("comment-draft-status").textContent="发送成功，已标记处理。";await commentsLoad();commentSummaryRefresh();}
  else $("comment-draft-status").textContent=result.message||"发送结果未确认，请在平台核对，勿重复发送。";
 }catch(e){$("comment-draft-status").textContent="未确认发送结果："+e.message+"；请在平台核对。";}
 finally{commentDraftControls(false);}
};
$("comment-draft-done").onclick=async()=>{
 if(!commentDraftTarget||commentDraftBusy||!confirm("已在对应平台成功发送回复？此操作仅更新本地处理状态。"))return;
 const t=commentDraftTarget;if(!await saveCommentDraft())return;commentDraftControls(true);
 try{if(t.event_id)await postJSON("/api/interaction-inbox/mark",{platform:t.platform,account_id:t.account_id,event_id:t.event_id,handled:true});else await postJSON("/api/comment-inbox/mark",{work_id:t.work_id,comment_id:t.comment_id,handled:true});$("comment-draft-status").textContent="已标记处理（人工确认）";await commentsLoad();commentSummaryRefresh();}
 catch(e){$("comment-draft-status").textContent="更新状态失败："+e.message;}
 finally{commentDraftControls(false);}
};
let commentSearchTimer;
$("comment-search").oninput=()=>{clearTimeout(commentSearchTimer);commentOffset=0;commentSearchTimer=setTimeout(commentsLoad,250);};
async function commentReview(action,data,events=[]){
 if(commentsBusy)return;
 commentsBusy=true;let error="";
 try{
  if(action!=="handle-page"||data.items.length)await postJSON("/api/comment-inbox/"+action,data);
  for(let i=0;i<events.length;i+=100)await postJSON("/api/interaction-inbox/mark-batch",{events:events.slice(i,i+100),handled:true});
 }
 catch(e){error=e.message;}
 finally{commentsBusy=false;await commentsLoad();commentSummaryRefresh();if(error)$("comment-status").textContent=error;}
}
async function commentMark(c,handled){
 if(commentsBusy)return;commentsBusy=true;let error="";
 try{if(c.event_id)await postJSON("/api/interaction-inbox/mark",{platform:c.platform,account_id:c.account_id,event_id:c.event_id,handled});else await postJSON("/api/comment-inbox/mark",{work_id:c.work_id,comment_id:c.comment_id,handled});}
 catch(e){error="保存失败："+e.message;}
 finally{commentsBusy=false;await commentsLoad();commentSummaryRefresh();if(error)$("comment-status").textContent=error;}
}
async function commentSync(work_id){if(commentsBusy)return;commentsBusy=true;$("comment-status").textContent="正在收取作品评论…";let message="";try{const result=await postJSON("/api/comment-inbox/sync",{work_id});message=commentStates[result.state]||"待确认";}catch(e){message="收取失败："+e.message;}finally{commentsBusy=false;await commentsLoad();$("comment-status").textContent=message;}}
$("comment-platform").onchange=()=>{$("comment-account").value="";commentOffset=0;commentsLoad();};$("comment-account").onchange=$("comment-state").onchange=()=>{commentOffset=0;commentsLoad();};$("comment-prev").onclick=()=>{if(commentsPending||commentsBusy)return;commentOffset=Math.max(0,commentOffset-200);commentsLoad();};$("comment-next").onclick=()=>{if(commentsPending||commentsBusy)return;commentOffset+=200;commentsLoad();};$("comment-refresh").onclick=commentsLoad;$("comment-auto").onchange=async()=>{if(commentsBusy)return;commentsBusy=true;$("comment-auto").disabled=true;try{await postJSON("/api/comment-inbox/configure",{enabled:$("comment-auto").checked});}catch(e){$("comment-status").textContent="保存失败："+e.message;}finally{commentsBusy=false;await commentsLoad();}};
let commentDeliveryPending=false;
async function commentDeliveryLoad(){
 if(commentDeliveryPending)return;
 commentDeliveryPending=true;
 try{
  const [data]=await Promise.all([request("/api/comment-inbox/delivery"),(!catalogAccountsAt||Date.now()-catalogAccountsAt>=WORK_FILTER_TTL?refreshCatalogAccounts().catch(()=>null):Promise.resolve())]),box=$("comment-delivery-rows");
  box.replaceChildren();
  for(const row of data.rows||[]){
   const delay=row.delay_seconds==null?"—":row.delay_seconds+"秒";
   const elapsed=row.elapsed_ms==null?"—":(row.elapsed_ms/1000).toFixed(2)+"秒";
   tr(box,[row.target||"历史目标",(platforms[row.platform]||row.platform)+" / "+accountName(String(row.account_id)),commentTime(row.event_time),commentTime(row.finished_at||row.stamp),({sent:"已发送",retry:"等待补发",failed:"已失败",uncertain:"结果待确认"})[row.state]||"未知状态",delay+" / "+elapsed+" · "+(row.attempts??1)+"次"+(row.state==="retry"&&row.next_attempt?" · 下次 "+commentTime(row.next_attempt):"")]);
  }
  if(!data.rows?.length)tr(box,["暂无推送记录","—","—","—","—","—"]);
  $("comment-delivery-status").textContent="近7天：已发送 "+data.sent+" 条 · 结果待确认 "+data.uncertain+" 条 · 等待补发 "+(data.retry??0)+" 条 · 已失败 "+(data.failed??0)+" 条（最多显示最近100条）";
 }catch(e){$("comment-delivery-status").textContent="读取失败："+e.message;}
 finally{commentDeliveryPending=false;}
}
$("comment-delivery-refresh").onclick=commentDeliveryLoad;
$("comment-delivery-history").addEventListener("toggle",()=>{if($("comment-delivery-history").open)commentDeliveryLoad();});
setInterval(()=>{if(!document.hidden&&visibleView("view-notify-view")&&notifyPane==="feishu"&&$("comment-delivery-history").open)commentDeliveryLoad();},30000);
let interactionDeliveryPending=false;
async function interactionDeliveryLoad(){
 if(interactionDeliveryPending)return;
 interactionDeliveryPending=true;
 try{
  const [data]=await Promise.all([request("/api/interaction-inbox/delivery"),(!catalogAccountsAt||Date.now()-catalogAccountsAt>=WORK_FILTER_TTL?refreshCatalogAccounts().catch(()=>null):Promise.resolve())]),box=$("interaction-delivery-rows");
  box.replaceChildren();
  for(const row of data.rows||[]){
   const state=({sent:"已发送",retry:"等待补发",failed:"已失败",uncertain:"结果待确认"})[row.state]||"未知状态";
   const delay=row.delay_seconds==null?"—":row.delay_seconds+"秒",elapsed=row.elapsed_ms==null?"—":(row.elapsed_ms/1000).toFixed(2)+"秒";
   tr(box,[row.target||"历史目标",(platforms[row.platform]||row.platform)+" / "+accountName(String(row.account_id)),({likes:"赞和收藏",connections:"新增关注"})[row.category]||row.category,commentTime(row.event_time),commentTime(row.finished_at||row.stamp),state+" · "+(row.attempts??1)+"次"+(row.state==="retry"&&row.next_attempt?" · 下次 "+commentTime(row.next_attempt):""),delay+" / "+elapsed]);
  }
  if(!data.rows?.length)tr(box,["暂无推送记录","—","—","—","—","—","—"]);
  $("interaction-delivery-status").textContent="近7天：已发送 "+data.sent+" 条 · 等待补发 "+data.retry+" 条 · 已失败 "+data.failed+" 条 · 结果待确认 "+data.uncertain+" 条（最多显示最近100条）";
 }catch(e){$("interaction-delivery-status").textContent="读取失败："+e.message;}
 finally{interactionDeliveryPending=false;}
}
$("interaction-delivery-refresh").onclick=interactionDeliveryLoad;
$("interaction-delivery-history").addEventListener("toggle",()=>{if($("interaction-delivery-history").open)interactionDeliveryLoad();});
setInterval(()=>{if(!document.hidden&&visibleView("view-notify-view")&&notifyPane==="feishu"&&$("interaction-delivery-history").open)interactionDeliveryLoad();},30000);
function selectNotifications(pane){notifyPane=pane;$("notify-feishu").hidden=pane!=="feishu";$("notify-alert").hidden=pane!=="alert";$("notify-tab-feishu").setAttribute("aria-pressed",String(pane==="feishu"));$("notify-tab-alert").setAttribute("aria-pressed",String(pane==="alert"));if(pane==="feishu"){loadScopeAccounts("dm").then(targetsLoad);historyLoad();if($("dm-history").open)dmLog();if($("comment-delivery-history").open)commentDeliveryLoad();if($("interaction-delivery-history").open)interactionDeliveryLoad();}else alertsLoad();}
function networkControls(){const enabled=$("network-enabled").checked;for(const id of ["network-interface","network-password","network-native"])$(id).disabled=!networkLoaded||networkBusy||!enabled;const manual=$("network-interface").value==="manual";$("network-manual-field").hidden=!manual;$("network-host").disabled=!networkLoaded||networkBusy||!enabled||!manual;$("network-enabled").disabled=!networkLoaded||networkBusy;$("network-save").disabled=!networkLoaded||networkBusy;}
let networkInterfaces=[];
function networkOptions(selected,adapter=""){const select=$("network-interface");select.replaceChildren(new Option("自动选择（跟随网络）",""));for(const n of networkInterfaces){if(n.interface==="默认路由")continue;const option=new Option(n.interface+" · "+n.host+(n.default?"（默认）":"") +"（跟随网卡）","nic:"+n.host);option.dataset.interface=n.interface;select.add(option);}select.add(new Option("手动指定 IP","manual"));if(adapter){const options=[...select.options].filter(o=>o.dataset.interface===adapter);const found=options.find(o=>o.value==="nic:"+selected)||options[0];if(found)select.value=found.value;else{const waiting=new Option(adapter+"（等待网络恢复）","nic:"+selected);waiting.dataset.interface=adapter;select.add(waiting);select.value=waiting.value;}}else if(selected){select.value="manual";$("network-host").value=selected;}else select.value="";}
function showNetwork(data){$("network-enabled").checked=data.enabled;$("network-port").value=String(data.port);$("network-host").value=data.host||"";networkOptions(data.host||"",data.interface||"");$("network-password").placeholder=data.has_password?"留空保留已保存密码":"输入访问密码";$("network-native").checked=!data.enabled||data.native;showNetworkActive(data);if(data.config_error)$("network-message").textContent=data.config_error;}
function showNetworkActive(data){const a=data.active||{};$("network-state").textContent=a.enabled?(data.enabled&&(data.interface||!data.host||data.host===a.host)?"运行中":"配置待重启"):a.error?(data.live_apply&&data.enabled?"连接失败，自动重试":"启动失败"):data.enabled?"已配置，待启动":"未启用";$("network-url").replaceChildren();if(a.enabled&&a.host&&["http://","https://"].some(scheme=>a.url===scheme+a.host+":"+data.port)){const link=el("a",a.url);link.href=a.url;link.target="_blank";link.rel="noopener noreferrer";$("network-url").append("当前实际监听：",link);}else $("network-url").textContent=a.error||((data.enabled&&data.host)?"待启动：http://"+data.host+":"+data.port:"本机访问始终保留");}
let networkStatusPending=false;
async function networkStatusTick(){if(!networkConfigurable||settingsPane!=="network"||!visibleView("view-settings-view")||$("settings-network").hidden||networkBusy||networkStatusPending)return;networkStatusPending=true;try{const data=await request("/api/network");if(!networkBusy&&visibleView("view-settings-view")&&settingsPane==="network")showNetworkActive(data);}catch(_){}finally{networkStatusPending=false;}}
setInterval(networkStatusTick,10000);
async function networkLoad(){if(networkBusy)return;networkBusy=true;networkControls();try{const [data,interfaces]=await Promise.all([request("/api/network"),request("/api/network/interfaces").catch(()=>({interfaces:[]}))]);networkInterfaces=Array.isArray(interfaces.interfaces)?interfaces.interfaces:[];showNetwork(data);networkLoaded=true;}catch(e){$("network-message").textContent=e.message;}finally{networkBusy=false;networkControls();}}
$("network-enabled").onchange=networkControls;$("network-interface").onchange=networkControls;
$("lan-logout").onclick=async()=>{try{await postJSON("/api/session/logout",{});location.replace("/");}catch(e){$("status").textContent=e.message;}};
$("network-form").onsubmit=async e=>{e.preventDefault();if(networkBusy||!networkLoaded)return;const enabled=$("network-enabled").checked;if(enabled&&!confirm("登录后可使用全部工作台功能，包括发送消息、管理账号和更改网络设置。确认启用？HTTP 不加密，请仅在可信网络使用，不要进行公网端口转发。"))return;const selection=$("network-interface").value,adapter=$("network-interface").selectedOptions[0]?.dataset.interface||"";const payload={enabled,interface:adapter,host:selection==="manual"?$("network-host").value.trim():adapter?selection.slice(4):"",native:$("network-native").checked,password:$("network-password").value};networkBusy=true;networkControls();try{const data=await postJSON("/api/network",payload);$("network-password").value="";showNetwork(data);$("network-message").textContent=!data.live_apply?"配置已保存，重启服务后生效。":data.active?.error?"配置已保存，但监听启动失败："+data.active.error:data.active?.enabled?"配置已保存，局域网访问已生效。":"配置已保存，局域网访问已关闭。";}catch(e){$("network-message").textContent=e.message;}finally{networkBusy=false;networkControls();}};
for(const button of settingsControls)button.onclick=()=>go("settings-view",button.dataset.settingsPane);
$("notify-tab-feishu").onclick=()=>selectNotifications("feishu");$("notify-tab-alert").onclick=()=>selectNotifications("alert");
let interactionOffset=0,interactionPending=false,interactionRevision=0,interactionSaving=false,interactionRowsSignature=null,interactionMarkPending=false;
let interactionPageRows=[],interactionSelected=new Set(),interactionBatchError="";
const interactionKey=x=>JSON.stringify([x.platform,x.account_id,x.event_id]);
function interactionSelection(){
 const boxes=[...$("interaction-rows").querySelectorAll("input[data-interaction-key]")];
 for(const box of boxes){box.checked=interactionSelected.has(box.dataset.interactionKey);box.disabled=interactionMarkPending;}
 const count=interactionSelected.size,all=$("interaction-select-page");
 all.checked=boxes.length>0&&count===boxes.length;all.indeterminate=count>0&&count<boxes.length;all.disabled=!boxes.length||interactionMarkPending;
 $("interaction-selection").textContent="已选"+count+"条";
 $("interaction-batch-done").disabled=!count||interactionMarkPending;
 $("interaction-batch-undo").disabled=!count||interactionMarkPending;
}
async function interactionBatch(handled){
 if(interactionMarkPending||interactionPending||interactionSaving)return;
 const events=interactionPageRows.filter(x=>interactionSelected.has(interactionKey(x))).map(x=>({platform:x.platform,account_id:x.account_id,event_id:x.event_id}));
 if(!events.length||!confirm((handled?"标记处理":"撤销处理")+"选中的"+events.length+"条互动消息？仅影响本地状态。"))return;
 interactionMarkPending=true;interactionRevision++;interactionBatchError="";interactionSelection();
 try{await postJSON("/api/interaction-inbox/mark-batch",{events,handled});interactionSelected.clear();}
 catch(e){interactionBatchError="批量处理失败："+e.message;}
 finally{interactionMarkPending=false;interactionRevision++;interactionSelection();interactionLoad();}
}
$("interaction-select-page").onchange=()=>{interactionSelected=new Set($("interaction-select-page").checked?interactionPageRows.filter(x=>x.event_id).map(interactionKey):[]);interactionSelection();};
$("interaction-batch-done").onclick=()=>interactionBatch(true);
$("interaction-batch-undo").onclick=()=>interactionBatch(false);
const interactionKinds={mentions:"评论和@",likes:"赞和收藏",connections:"新增关注",notifications:"通知列表",unread_count:"未读数"};
function interactionSourceHint(platform,state){
 const douyin=platform==="douyin";
 const types={
  off:"未启用",
  count_only:douyin?"仅有未读计数，尚无通知明细。可在账号浏览器打开互动面板。":"仅有未读计数，尚无通知明细。",
  not_observed:douyin?"未收到通知响应。可在账号浏览器打开互动面板。":"未收到通知响应",
  douyin_panel_rows:"已读取面板明细",
  douyin_count_panel_closed:"只收到未读分组；请在该账号抖音网页右上角打开「通知」里的互动面板。",
  douyin_panel_empty:"当前面板为空",
  douyin_panel_unverified:"面板条目暂未识别",
  douyin_preview:"已收到通知列表，仅展示可核实的明细",
  douyin_request_failed:"通知列表请求失败",
  douyin_count_unknown:"未读数和明细均未确认",
  douyin_cached:"上次运行的快照，本次尚无响应",
  douyin_unverified:"未读数未确认",
  list_unverified:"列表结构未识别",
  list_empty:"当前分类返回空列表",
  list_seen:"已收到通知列表",
  resident_rows_seen:"已识别通知页条目",
  resident_list_unverified:"通知页有条目，格式未识别",
  resident_list_empty:"通知页当前分类为空",
  resident_state_unavailable:"已打开通知页，列表尚未就绪",
  resident_page_missing:"账号浏览器未打开通知页"
 };
 return types[state]||"尚未确认来源状态。";
}
let interactionOpenBusy=false,interactionOpenNotice=null;
function xhsNotificationAccount(accounts,selected){
 const candidates=(Array.isArray(accounts)?accounts:[]).filter(a=>a?.platform==="xhs"&&Number.isSafeInteger(a.id)&&a.id>0);
 const matches=selected?candidates.filter(a=>String(a.id)===selected):candidates;
 return matches.length===1?matches[0].id:null;
}
async function openXhsNotificationPage(account,button){
 if(interactionOpenBusy||!upstreamReady)return;
 interactionOpenBusy=true;button.disabled=true;
 interactionOpenNotice={account,message:"正在打开小红书账号浏览器…"};
 try{
  const r=await postJSON("/api/interaction-inbox/open-xhs-notifications",{account_id:account});
  const messages={logged_out:"账号浏览器已打开，请在小红书主站确认登录后点通知分类。",verification:"请在打开的账号浏览器完成平台验证，再点通知分类。",unconfirmed:"打开请求已发出，但未确认登录或到达通知页。请检查运行 MediaHub 的电脑上的账号浏览器。"};
  interactionOpenNotice={account,message:messages[r.login_state]||"账号浏览器已响应，正等采集器确认通知页。可在该浏览器选择通知分类。"};
 }catch(e){interactionOpenNotice={account,message:e.message};}
 finally{interactionOpenBusy=false;button.disabled=false;interactionLoad();}
}
// The native panel exposes relative labels, not necessarily IDs/dates. These
// read-only rows must not become pending, trigger delivery or enable replies.
const dyPanelSection=el("section","","panel");
dyPanelSection.hidden=true;
dyPanelSection.setAttribute("aria-label","抖音互动面板明细");
$("view-interaction-view").append(dyPanelSection);
let dyPanelSignature="";
function renderDyPanels(panels,previews){
 const visible=(panels||[]).filter(p=>p.snapshot_at && Array.isArray(p.rows)&&p.rows.length);
 dyPanelSection.hidden=!visible.length&&!previews.length;
 const sig=JSON.stringify([visible.map(p=>[p.account_id,p.account_name,p.state,p.snapshot_at,p.rows]),previews]);
 if(sig===dyPanelSignature)return;
 dyPanelSignature=sig;
 dyPanelSection.replaceChildren();
 if(previews.length){
  dyPanelSection.append(el("h2","抖音通知预览"),el("p","仅显示近期列表中有编号和时间、但未能确认类型的通知。按账号和作品汇总，不计入待处理，不推送。","small muted"));
  const wrap=el("div","","table-wrap"),table=el("table","","comment-table");
  const head=table.createTHead().insertRow(),body=table.createTBody();
  for(const label of ["账号","关联作品","通知数","最近通知"])head.append(el("th",label));
  for(const item of previews){
   const title=item.work_title||(item.work_id?"作品 ID "+item.work_id:"未关联作品");
   styleMessageRow(tr(body,[item.account_name,title,item.notices+" 条",stamp(item.latest)]),["author","content","status-cell","time"]);
  }
  wrap.append(table);dyPanelSection.append(wrap);
 }
 if(visible.length)dyPanelSection.append(el("h2","抖音互动面板明细（只读）"));
 for(const group of visible){
  dyPanelSection.append(el("p",group.account_name+" · 上次读取 "+stamp(group.snapshot_at),"small muted"));
  const wrap=el("div","","table-wrap"),table=el("table","","comment-table");
  const head=table.createTHead().insertRow(),body=table.createTBody();
  for(const label of ["客户","互动","内容","平台显示时间"])head.append(el("th",label));
  for(const row of group.rows)styleMessageRow(tr(body,[row.actor,row.action,row.body||"—",row.time_label]),["author","status-cell","content","time"]);
  wrap.append(table);dyPanelSection.append(wrap);
 }
}
function douyinReadHint(info){
 if(!info)return "等待轮询";
 const reasons={bridge_failed:"本机通知接口不可用或超时",page_load:"通知页加载失败",entry_missing:"未找到通知入口",detail_missing:"已打开通知，未收到明细",
  panel_only:"已读取面板预览",schema_unknown:"收到列表，未识别单条消息",isolation:"临时页未就绪",
  supplement_failed:"补读未收到有效响应",list_timeout:"等待通知列表超时",list_invalid:"列表响应格式无效",
  list_oversized:"通知列表超出读取上限",platform_rejected:"平台拒绝读取",platform_http:"平台返回错误",
  login_missing:"需要登录抖音主站",count_only:"只收到未读分组",verification:"需要手动验证"};
 const states={auth_required:"需登录抖音主站",guarded:"账号暂缓读取",manual_window:"手动窗口使用中",
  browser_error:"账号浏览器读取失败",unsupported:"读取通道未就绪",disabled:"暂停读取",
  selector_missing:"未找到通知入口",no_detail:"未收到通知明细",partial:"已读取部分内容"};
 const hold={busy:"本机采集任务排队中，稍后复查",probe_gap:"等待恢复探测间隔结束",cooldown:"平台风控冷却中",probe_only:"账号正在逐步恢复"};
 const detail=info.state==="guarded"&&hold[info.hold]?hold[info.hold]:info.state==="ok"?(info.read_source==="supplement"?"补读核实 ":"核实 ")+info.verified+" 条通知":reasons[info.reason]||states[info.state]||"等待轮询";
 return detail+(info.at?" · "+stamp(info.at):"")+(info.next_at?" · 下次检查 "+stamp(info.next_at):"");
}
$("interaction-all-comments").onclick=()=>{
 $("comment-platform").value="douyin";
 $("comment-account").value="";
 $("comment-state").value="";
 $("comment-search").value="";
 commentOffset=0;
 document.querySelector('[data-tab="comments-view"]').click();
};
function renderInteractionWorks(data,platform,account,category,state){
 const panel=$("interaction-works"),box=$("interaction-work-rows");
 panel.hidden=true;box.replaceChildren();$("interaction-work-count").textContent="";
 if(data.offset||!["","douyin"].includes(platform)||!["","mentions"].includes(category))return;
 const source=data.douyin_comments;
 if(!source)return;
 if(source.available===false){
  box.textContent="作品评论暂时读取失败，请到评论管理查看。";
  panel.hidden=false;return;
 }
 let pending=0;
 for(const c of source.rows||[]){
  if(!c.item_id||!c.comment_id||!c.account_id||!c.stamp||(account&&String(c.account_id)!==account)||(state&&state!==c.status))continue;
  if((data.rows||[]).some(e=>e.platform==="douyin"&&e.account_id===c.account_id&&e.note_id===c.item_id&&e.comment_id===c.comment_id))continue;
  const row=el("p","");
  row.append(el("strong",(c.actor||"未知评论人")+"  "),document.createTextNode(c.body||"非文本评论"),
   el("div",[c.account_name,c.title,commentTime(c.stamp),commentHandling[c.status]].filter(Boolean).join(" · "),"muted"));
  if(c.status==="pending")pending++;
  box.append(row);
 }
 $("interaction-work-count").textContent="· 预览 "+box.childElementCount+" 条 · 其中待处理 "+pending+" 条";
 panel.hidden=!box.childElementCount;
}
async function interactionLoad(){
 if(interactionPending||interactionSaving||interactionMarkPending)return;
 interactionPending=true;
 const rev=interactionRevision,platform=$("interaction-platform").value,account=$("interaction-account").value,category=$("interaction-category").value,state=$("interaction-state").value;
 try{
  const data=await request("/api/interaction-inbox?"+new URLSearchParams({platform,account,category,state,offset:String(interactionOffset),include_work_comments:"1"}));
  if(rev!==interactionRevision)return;
  const select=$("interaction-account");
  const choices=(data.accounts||[]).filter(a=>!platform||a.platform===platform)
    .map(a=>[(platforms[a.platform]||a.platform)+" · "+a.name,String(a.id)]);
  syncSelectOptions(select,[["全部账号",""],...choices]);
  if(account&&select.value!==account){dyPanelSection.hidden=true;interactionOffset=0;interactionRevision++;return;}
  renderInteractionWorks(data,platform,account,category,state);
  const previews=data.enabled&&Array.isArray(data.douyin_previews)?data.douyin_previews:[];
  renderDyPanels(data.enabled&&data.douyin_panels,previews);
  const sources=$("interaction-sources");
  const sourceRows=Array.isArray(data.source_status)?data.source_status:[];
  sources.replaceChildren(...sourceRows.flatMap(x=>{
   if(!x||(x.platform!=="douyin"&&x.platform!=="xhs")||(platform&&x.platform!==platform))return [];
   if(x.platform==="douyin"&&data.enabled&&Array.isArray(data.douyin_sources)&&data.douyin_sources.length){
    return data.douyin_sources.map(row=>{
     const hint=data.douyin_auto?douyinReadHint(row.automatic):interactionSourceHint("douyin",row.state);
     return el("li","抖音 · "+row.account_name+" · "+hint);
    });
   }
   const li=document.createElement("li");
   const idleXhs=x.platform==="xhs"&&data.enabled&&["resident_page_missing","not_observed","count_only"].includes(x.state);
   li.textContent=(platforms[x.platform]||x.platform)+" · "+(idleXhs&&data.xhs_auto?
    "尚未收到通知明细":interactionSourceHint(x.platform,x.state));
   const passive=x.platform==="xhs"&&Array.isArray(data.xhs_passive_accounts)?data.xhs_passive_accounts:[];
   for(const entry of (data.accounts||[]).filter(a=>a.platform==="xhs"&&passive.includes(a.id))){
    li.append(el("div",entry.name+" · 自动读取暂停；打开通知页后可接收网页实际载入的消息。","muted"));
   }
   if(x.platform==="xhs"&&data.enabled){
    const target=xhsNotificationAccount(data.accounts,account);
    if(idleXhs||(target&&passive.includes(Number(target)))){
     if(target){
      const button=el("button","打开小红书通知");
      button.type="button";button.disabled=interactionOpenBusy||!upstreamReady;
      button.onclick=()=>openXhsNotificationPage(target,button);
      li.append(" ",button);
     }else if(!account)li.append(" 有多个账号时，请先选择一个小红书账号。");
    }
    if(target&&interactionOpenNotice?.account===target)li.append(" ",el("span",interactionOpenNotice.message,"muted"));
   }
   return [li];
  }));
  if(Number.isSafeInteger(data.offset)&&data.offset>=0)interactionOffset=data.offset;
  interactionPageRows=data.rows||[];
  const currentKeys=new Set(interactionPageRows.map(interactionKey));
  interactionSelected=new Set([...interactionSelected].filter(k=>currentKeys.has(k)));
  const body=$("interaction-rows"),signature=JSON.stringify(interactionPageRows);
  if(signature!==interactionRowsSignature){
  interactionRowsSignature=signature;body.replaceChildren();
  for(const x of data.rows||[]){
   const line=tr(body,[(x.deleted_origin?"已删除 · ":"")+(x.body||x.title)+(x.body&&x.title?" · "+x.title:""),x.actor||"—",(platforms[x.platform]||x.platform)+" · "+x.account_name,interactionKinds[x.category]||x.category,x.note_title||"—",stamp(x.event_time)]);
   const check=document.createElement("input");check.type="checkbox";check.dataset.interactionKey=interactionKey(x);check.setAttribute("aria-label","选择互动消息 "+(x.actor||x.title||""));check.disabled=!x.event_id;check.onchange=()=>{if(check.checked)interactionSelected.add(check.dataset.interactionKey);else interactionSelected.delete(check.dataset.interactionKey);interactionSelection();};
   if(x.event_id){line.firstElementChild.prepend(check,document.createTextNode(" "));}
   const td=el("td"),button=el("button",x.handled_at?"撤销处理":"标记处理");button.type="button";button.disabled=!x.event_id;
   button.onclick=async()=>{if(interactionMarkPending)return;interactionMarkPending=true;button.disabled=true;interactionRevision++;try{await postJSON("/api/interaction-inbox/mark",{platform:x.platform,account_id:x.account_id,event_id:x.event_id,handled:!x.handled_at});}catch(e){$("interaction-status").textContent="处理失败："+e.message;}finally{interactionMarkPending=false;button.disabled=false;interactionRevision++;interactionLoad();}};
   td.append(button);
   if(!x.deleted_origin&&x.platform==="xhs"&&x.category==="mentions"&&x.note_id&&x.comment_id&&x.event_id&&x.body){
    const reply=el("button","回复草稿");reply.type="button";reply.onclick=()=>openCommentDraft(x);td.append(reply);
   }
   line.append(td);
   styleMessageRow(line,["content","author","account","status-cell","work","time","actions"]);
  }
 }
  interactionSelection();
  const observations=$("interaction-observations");observations.replaceChildren();
  for(const x of data.observations||[])if((!platform||x.platform===platform)&&(!account||String(x.account_id)===account))tr(observations,[(platforms[x.platform]||x.platform)+" · "+x.account_name,interactionKinds[x.category]||x.category,x.http_status,({invalid:"无效响应",rejected:"平台拒绝",unknown:"结构未识别",oversized:"响应过大",read_timeout:"读取超时",read_error:"读取失败",backlog:"接收积压",count_shape:"仅计数",notice_list_v2:"列表结构已识别",notice_list:"列表结构已识别",notices:"列表结构已识别",message_list:"列表结构已识别",messageList:"列表结构已识别"})[x.schema_kind]||"未确认",x.rows_count==null?"未确认":x.rows_count,stamp(x.stamp)]);
  const unread=$("interaction-unread");unread.replaceChildren();
  for(const x of data.unread_snapshots||[])tr(unread,[(platforms[x.platform]||x.platform)+" · "+x.account_name,x.category==="unreadCount"?"全部未读":interactionKinds[x.category]||x.category,x.count,stamp(x.stamp)]);
  if(!unread.children.length)tr(unread,["暂无网页未读快照","—","—","—"]);
  const dy=$("douyin-interaction-auto");
  if(dy){dy.checked=!!data.douyin_auto;dy.disabled=!data.enabled;}
  $("interaction-auto").checked=!!data.enabled;$("interaction-auto").disabled=false;const xa=$("xhs-interaction-auto");if(xa){xa.checked=!!data.xhs_auto;xa.disabled=!data.enabled;}
  $("interaction-status").textContent="互动通知 · "+(data.enabled?"":"接收未启用 · ")+((data.rows||[]).length?"本页 "+data.rows.length+" 条":previews.length?"暂无已核实的互动明细":"暂无匹配的本地通知")+" · 待处理 "+(data.pending??"—")+" · 已处理 "+(data.handled??"—")+(interactionBatchError?" · "+interactionBatchError:"");
  if(previews.length)$("interaction-status").textContent+=" · 另有 "+previews.reduce((n,x)=>n+x.notices,0)+" 条抖音通知可在下方预览";
  if(data.enabled&&data.douyin_auto&&Array.isArray(data.douyin_sources)&&data.douyin_sources.length){
   const accounts=data.douyin_sources;
   const ok=accounts.filter(x=>x.automatic?.state==="ok").length;
   const deferred=accounts.filter(x=>x.automatic?.state==="guarded").length;
   const waiting=accounts.filter(x=>!x.automatic).length;
   $("interaction-status").textContent+=" · 抖音 "+(accounts.length===1?douyinReadHint(accounts[0].automatic):
    "已核实 "+ok+"/"+accounts.length+" 个账号"+(deferred?" · 暂缓 "+deferred:"")+(waiting?" · 等待轮询 "+waiting:"")+"，详见接收状态");
  }
  $("interaction-page").textContent="第"+(Math.floor(interactionOffset/100)+1)+"页"+(Number.isInteger(data.total)?" / "+Math.max(1,Math.ceil(data.total/100))+"页 · "+data.total+"条":"");
  $("interaction-prev").disabled=interactionOffset===0;$("interaction-next").disabled=!data.has_more;
 }catch(e){if(rev===interactionRevision){$("interaction-works").hidden=true;dyPanelSection.hidden=true;$("interaction-auto").disabled=true;$("interaction-status").textContent="读取失败："+e.message;$("interaction-sources").replaceChildren();}}
 finally{interactionPending=false;if(rev!==interactionRevision&&visibleView("view-interaction-view"))interactionLoad();}
}
$("interaction-platform").onchange=()=>{$("interaction-works").hidden=true;$("interaction-account").value="";interactionSelected.clear();interactionBatchError="";interactionSelection();interactionOffset=0;interactionRevision++;$("interaction-sources").replaceChildren();interactionLoad();};
$("interaction-account").onchange=$("interaction-category").onchange=$("interaction-state").onchange=()=>{$("interaction-works").hidden=true;interactionSelected.clear();interactionBatchError="";interactionSelection();interactionOffset=0;interactionRevision++;$("interaction-sources").replaceChildren();interactionLoad();};
$("interaction-prev").onclick=()=>{if(!interactionPending&&!interactionMarkPending&&!interactionSaving){interactionSelected.clear();interactionSelection();interactionOffset=Math.max(0,interactionOffset-100);interactionLoad();}};
$("interaction-next").onclick=()=>{if(!interactionPending&&!interactionMarkPending&&!interactionSaving){interactionSelected.clear();interactionSelection();interactionOffset+=100;interactionLoad();}};
$("interaction-refresh").onclick=interactionLoad;
for(const platform of ["xhs","douyin"]){
 const toggle=$(platform+"-interaction-auto");
 if(toggle)toggle.onchange=async()=>{
  if(interactionSaving)return;
  interactionSaving=true;interactionRevision++;
  for(const id of ["interaction-auto","xhs-interaction-auto","douyin-interaction-auto"])$(id).disabled=true;
  try{await postJSON("/api/interaction-inbox/configure",{enabled:$("interaction-auto").checked,[platform+"_auto"]:toggle.checked});}
  catch(e){$("interaction-status").textContent="保存失败："+e.message;}
  finally{interactionSaving=false;interactionLoad();}
 };
}
for(const id of ["interaction-platform","interaction-account","interaction-category","interaction-state","interaction-auto"]){
 $(id).addEventListener("change",()=>{dyPanelSection.hidden=true;});
}
// Read the local inbox only. Never reload a platform tab or open a notification.
setInterval(()=>{if(!document.hidden&&visibleView("view-interaction-view")&&!interactionOpenBusy)interactionLoad();},5000);
$("interaction-auto").onchange=async()=>{
 if(interactionSaving)return;
 interactionSaving=true;interactionRevision++;
 for(const id of ["interaction-auto","xhs-interaction-auto","douyin-interaction-auto"])$(id).disabled=true;
 try{await postJSON("/api/interaction-inbox/configure",{enabled:$("interaction-auto").checked});}
 catch(e){$("interaction-status").textContent="保存失败："+e.message;}
 finally{interactionSaving=false;interactionLoad();}
};
const navByTab=new Map([...document.querySelectorAll(".nav-button[data-tab]")].map(b=>[b.dataset.tab,b]));
function go(tab,pane=null,writeHistory=true){
 if(tab==="notify-view"){tab="settings-view";pane="notifications";}
 const nav=navByTab.get(tab);
 if(!nav)return;
 if(tab!=="logs-view")cancelLogRead();
 $("location-title").textContent=nav.querySelector("span")?.textContent.trim()||nav.textContent.trim();
 for(const view of document.querySelectorAll(".view"))view.hidden=view.id!=="view-"+tab;
 for(const b of navByTab.values()){
  const current=b===nav;b.classList.toggle("active",current);
  if(current)b.setAttribute("aria-current","page");else b.removeAttribute("aria-current");
 }
 if(tab==="report"){reportAccountOptions();refreshReport();}
 if(tab==="account-list")accountsLoad();
 if(tab==="work-list")worksPage(true,0,true);
 if(tab==="inbox-view")inboxLoad();
 if(tab==="comments-view"){commentsLoad();commentSummaryRefresh();}
 if(tab==="interaction-view")interactionLoad();
 if(tab==="logs-view")logLoad();
 if(tab==="settings-view")selectSettings(pane||settingsPane);
 const hash="#"+(tab==="settings-view"?"settings/"+settingsPane:tab);
 if(writeHistory&&location.hash!==hash)history.pushState(null,"",hash);
 window.scrollTo(0,0);
}
function restoreWorkspaceRoute(){
 const route=location.hash.slice(1);
 if(route==="notify-view"||route==="view-notify-view")go("notify-view",null,false);
 else if(route.startsWith("settings/"))go("settings-view",route.slice(9),false);
 else if(navByTab.has(route))go(route,null,false);
 else if(!route)go("report",null,false);
}
for(const [tab,button] of navByTab)button.onclick=()=>go(tab);
window.addEventListener("hashchange",restoreWorkspaceRoute);
function accountLabel(a){return a.alias||a.nickname||("#"+a.id);}
function accountName(id){const a=catalogAccounts.find(a=>String(a.id)===String(id));return a?accountLabel(a):"账号 #"+id;}
function accountOptionLabel(a){const name=accountLabel(a),platform=platforms[a.platform]||a.platform;const duplicate=catalogAccounts.some(x=>x.id!==a.id&&x.platform===a.platform&&accountLabel(x)===name);return platform+" · "+name+(duplicate?" · #"+a.id:"");}
function catalogQuery(values){return new URLSearchParams(values).toString();}
function appendAction(parent,row,values,caption,fn){const r=tr(parent,values);const cell=el("td","");const button=el("button",caption);button.onclick=fn;cell.append(button);r.append(cell);return button;}
let catalogAccountsPending=null,catalogOrderRevision=0,catalogAccountsAt=0;
async function refreshCatalogAccounts(){if(!catalogAccountsPending){const revision=catalogOrderRevision;catalogAccountsPending=request("/api/catalog/accounts").then(rows=>{if(revision===catalogOrderRevision){catalogAccounts=rows;catalogAccountsAt=Date.now();}return catalogAccounts;}).finally(()=>{catalogAccountsPending=null;});}return catalogAccountsPending;}
let reportAccountDirectory=[];
function reportAccountSummary(){const count=$("report-account-options").querySelectorAll("input:checked").length;$("report-account-summary").textContent=count?"已选 "+count+" 个账号":"全部账号";}
let reportOptionsSignature=null;
function renderReportAccountOptions(clear=false){const box=$("report-account-options"),chosen=new Set(clear?[]:[...box.querySelectorAll("input:checked")].map(x=>x.value));const group=$("report-group").value,platform=$("platform").value,rows=reportAccountDirectory.filter(a=>(!group||a.group_name===group)&&(!platform||a.platform===platform)),signature=JSON.stringify(rows.map(a=>[String(a.id),accountOptionLabel(a)]));if(signature===reportOptionsSignature){if(clear)for(const check of box.querySelectorAll("input:checked"))check.checked=false;reportAccountSummary();return;}const focused=box.contains(document.activeElement)?document.activeElement.value:null;reportOptionsSignature=signature;box.replaceChildren();for(const a of rows){const label=el("label","","compact");const check=document.createElement("input");check.type="checkbox";check.value=String(a.id);check.checked=chosen.has(check.value);check.onchange=()=>{if(box.querySelectorAll("input:checked").length>100){check.checked=false;$("error").textContent="最多选择100个账号";}reportAccountSummary();};label.append(check,document.createTextNode(accountOptionLabel(a)));box.append(label);if(check.value===focused)check.focus({preventScroll:true});}if(!box.children.length)box.append(el("p","暂无账号","muted"));reportAccountSummary();}
async function reportAccountOptions(){try{reportAccountDirectory=await refreshCatalogAccounts();const group=$("report-group"),groups=[...new Set(reportAccountDirectory.map(a=>a.group_name).filter(Boolean))].sort();syncSelectOptions(group,[["全部分组",""],...groups.map(g=>[g,g])]);renderReportAccountOptions();updateReportActions();}catch(e){$("error").textContent="账号列表暂不可用："+e.message;}}
$("report-group").onchange=()=>renderReportAccountOptions(true);
$("platform").onchange=()=>{const metric=$("platform").value==="xhs"?"reads":"plays";for(const id of ["platform-chart-metric","rank-metric","account-rank-metric"])if(["plays","reads"].includes($(id).value))$(id).value=metric;renderReportAccountOptions(true);};
$("report-accounts-clear").onclick=()=>{renderReportAccountOptions(true);updateReportActions();};
$("filters").addEventListener("change",()=>{updateReportActions();if(!reportScopeReady()&&!reportLoading&&current){const state=$("report-state");state.dataset.state="ready";state.textContent="筛选已更改，点击查询更新数据。";}});
document.addEventListener("click",e=>{const picker=$("report-account-picker");if(picker.open&&!picker.contains(e.target))picker.open=false;});document.addEventListener("keydown",e=>{const picker=$("report-account-picker");if(e.key==="Escape"&&picker.open){picker.open=false;$("report-account-summary").focus();}});
const syncStates={partial:"部分同步",submitting:"提交中",running:"同步中",completed:"完成",failed:"失败",skipped:"暂缓",canceled:"取消",uncertain:"结果未知"};
let accountRunsFingerprint=null;
function renderAccountSyncRuns(runs){
 if(!$("account-sync-history").open)return;
 const labels=new Map(catalogAccounts.map(a=>[a.id,accountLabel(a)]));
 const rows=runs.map(r=>[new Date(r.started*1000).toLocaleString(),labels.get(r.account_id)||String(r.account_id),r.trigger==="auto"?"定时":"手动",syncStates[r.status]||r.status,r.detail||"—"]);
 const fingerprint=JSON.stringify(rows);if(fingerprint===accountRunsFingerprint)return;
 accountRunsFingerprint=fingerprint;
 const box=$("account-sync-runs");box.replaceChildren();
 for(const row of rows)tr(box,row);
 if(!rows.length)tr(box,["暂无记录","—","—","—","—"]);
}
$("account-sync-history").addEventListener("toggle",()=>{if($("account-sync-history").open){renderAccountSyncRuns(accountSyncData.runs);loadAccountSyncRuns();}});
let accountSyncData={plans:[],runs:[]},accountSyncPending=null,accountSubmitPending=false;
function updateAccountSyncState(){
 const latest=new Map(),busy=accountSyncData.runs.some(r=>["running","submitting"].includes(r.status));
 for(const r of accountSyncData.runs)if(!latest.has(String(r.account_id)))latest.set(String(r.account_id),r);
 for(const b of $("catalog-accounts").querySelectorAll("button[data-sync-account]")){
   const row=latest.get(b.dataset.syncAccount),state=row?.status||"";
   const hold=accountSyncData.cooldowns?.[b.dataset.syncAccount];
   const cooling=(hold?.manual===true||hold?.until>Date.now()/1000)&&b.dataset.active==="true"&&!["running","submitting"].includes(state);
   const disabled=accountSubmitPending||busy||b.dataset.active!=="true"||!upstreamReady||cooling;
   if(b.disabled!==disabled)b.disabled=disabled;
   const buttonText=cooling?"冷却中":["running","submitting"].includes(state)?(syncStates[state]||state):"同步作品";
   if(b.textContent!==buttonText)b.textContent=buttonText;
   const caption=b.closest("td").querySelector(".sync-inline");
   if(caption.dataset.state!==state)caption.dataset.state=state;
   const detail=row?.detail||"",showDetail=!!(row&&["failed","uncertain","skipped","partial"].includes(state)&&detail);
   const pause=cooling&&hold.manual?"暂缓同步 · 平台要求人工验证":cooling?(hold.shared?"共享网络出口冷却":"平台风险冷却")+" · 预计至 "+new Date(hold.until*1000).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false})+"（北京时间）":"";
   const captionText=cooling?pause:(row?(syncStates[state]||state)+" · "+new Date(row.started*1000).toLocaleString():"")+(showDetail?" · "+detail:"");
   if(caption.textContent!==captionText)caption.textContent=captionText;
   if(caption.title!==(pause||detail))caption.title=pause||detail;
   const whiteSpace=cooling||showDetail?"normal":"";
   if(caption.style.whiteSpace!==whiteSpace)caption.style.whiteSpace=whiteSpace;
   if(visibleView("view-account-list")&&Number.isSafeInteger(row?.id)){
     const run=String(row.id);
     if(["running","submitting"].includes(state)){
       if(b.dataset.pendingSyncRun!==run)b.dataset.pendingSyncRun=run;
     }else if(row.finished!=null&&b.dataset.pendingSyncRun===run){
       delete b.dataset.pendingSyncRun;
       postJSON("/api/account-sync/rendered",{run_id:row.id}).catch(()=>{
         if(b.isConnected&&!b.dataset.pendingSyncRun)b.dataset.pendingSyncRun=run;
       });
     }
   }
 }
 const count=$("account-sync-history-count"),countText=accountSyncData.runs.length?accountSyncData.runs.length+" 条记录":"";
 if(count.textContent!==countText)count.textContent=countText;
}
async function refreshAccountSyncData(){
 if(!accountSyncPending)accountSyncPending=request("/api/account-sync").then(data=>{accountSyncData=data;renderAccountSyncRuns(data.runs);updateAccountSyncState();if($("account-sync-status").textContent)$("account-sync-status").textContent="";return data;}).finally(()=>{accountSyncPending=null;});
 return accountSyncPending;
}
async function loadAccountSyncRuns(){try{await refreshAccountSyncData();}catch(e){$("account-sync-status").textContent="记录刷新失败："+e.message;}}
async function submitAccountSync(a){
 if(accountSubmitPending)return;accountSubmitPending=true;updateAccountSyncState();
 try{const result=await postJSON("/api/catalog/sync-account",{account_id:a.id});$("accounts-status").textContent=result.accepted?"已提交，等待作品同步完成":result.message;
 if(result.accepted){accountSyncData.runs=[{id:result.run_id,account_id:a.id,status:"running",started:Date.now()/1000,detail:"已提交上游"},...accountSyncData.runs];updateAccountSyncState();}
 await refreshAccountSyncData();
 }catch(e){$("accounts-status").textContent=e.message;}finally{accountSubmitPending=false;updateAccountSyncState();}
}
let accountOrderPending=false;
async function moveAccount(a,target,direction){if(accountOrderPending||!target)return;accountOrderPending=true;renderCatalogAccounts();try{const rows=await postJSON("/api/account-order",{account_id:a.id,target_id:target.id,direction});catalogOrderRevision++;catalogAccounts=rows;catalogAccountsAt=Date.now();reportAccountDirectory=rows;renderReportAccountOptions();fillWorkAccounts();renderCatalogAccounts();$("accounts-status").textContent="账号顺序已保存";}catch(e){$("accounts-status").textContent="排序失败："+e.message;}finally{accountOrderPending=false;for(const b of $("catalog-accounts").querySelectorAll("button[data-order-direction]"))b.disabled=b.dataset.boundary==="true";}}
function renderCatalogAccounts(){
 const box=$("catalog-accounts"),selected=$("accounts-platform").value,state=$("accounts-state").value,q=$("accounts-search").value.trim().toLowerCase(),syncPlans=new Map(accountSyncData.plans.map(p=>[p.account_id,p]));
 const rows=catalogAccounts.filter(a=>(!selected||a.platform===selected)&&(!state||(state==="active"?a.status==="active":a.status!=="active"))&&(!q||[a.alias,a.nickname,a.group_name,a.id,platforms[a.platform]].some(v=>String(v??"").toLowerCase().includes(q))));
 box.replaceChildren();
 for(const [index,a] of rows.entries()){
  const b=appendAction(box,a,[platforms[a.platform],accountLabel(a),a.group_name||"—",a.status==="active"?"已登录":"需检查",a.follower_count>0?fmt(a.follower_count):"—",a.aweme_count>0?fmt(a.aweme_count):"—",""],"同步作品",()=>submitAccountSync(a));
  b.dataset.syncAccount=String(a.id);b.dataset.active=String(a.status==="active");
  const nameCell=b.closest("tr").children[1],order=el("span","","account-order-controls");nameCell.title="账号 ID："+a.id;
  for(const [direction,step,label,arrow] of [["up",-1,"上移","↑"],["down",1,"下移","↓"]]){const target=rows[index+step],move=el("button",arrow);move.type="button";move.dataset.orderDirection=direction;move.dataset.boundary=String(!target);move.setAttribute("aria-label",accountLabel(a)+" "+label);move.title=label;move.disabled=accountOrderPending||!target;move.onclick=()=>moveAccount(a,target,direction);order.append(move);}
  nameCell.prepend(order);
  const cell=b.parentElement,actions=el("div","","catalog-account-actions");cell.replaceChildren(actions,el("span","","sync-inline"));actions.append(b);
  const more=document.createElement("select");more.setAttribute("aria-label",accountLabel(a)+" 更多操作");more.append(new Option("更多",""),new Option("编辑","edit"),new Option("重新登录","login"));more.onchange=()=>{const action=more.value;more.value="";if(action==="edit"){$("account-meta-form").hidden=false;$("meta-id").value=a.id;$("meta-alias").value=a.alias||"";$("meta-group").value=a.group_name||"";$("meta-alias").focus();}else if(action==="login"&&confirm("重新登录可能使原登录态暂时失效，继续？"))beginLogin({account_id:a.id});};actions.append(more);
  const interval=document.createElement("select");interval.setAttribute("aria-label",accountLabel(a)+" 自动同步周期");for(const n of [0,1,3,6,12,24])interval.append(new Option(n===1?"全自动（风控）":n?n+"小时":"关闭",String(n)));
  const plan=syncPlans.get(a.id),defaultHours=1,selectedHours=plan?(plan.enabled?plan.hours:0):defaultHours;interval.value=String(selectedHours);interval.title="全自动：每账号至少间隔1小时，遵守 CreatorHub 风控、登录状态及任务互斥";interval.disabled=a.status!=="active"&&!plan?.enabled;
  interval.onchange=async()=>{const hours=Number(interval.value);interval.disabled=true;try{await postJSON("/api/account-sync/configure",{account_id:a.id,hours:hours||plan?.hours||defaultHours,enabled:hours>0});await accountsLoad();}catch(e){$("accounts-status").textContent=e.message;interval.value=String(selectedHours);interval.disabled=false;}};
  cell.previousElementSibling.replaceChildren(interval);
 }
 if(!rows.length)tr(box,["暂无匹配账号",...Array(7).fill("—")]);$("accounts-status").textContent=rows.length+" / "+catalogAccounts.length+" 个账号";updateAccountSyncState();
}
async function accountsLoad(){const generation=++accountsGeneration;try{const [accounts,sync]=await Promise.allSettled([refreshCatalogAccounts(),refreshAccountSyncData()]);if(generation!==accountsGeneration)return;if(accounts.status==="rejected")throw accounts.reason;renderCatalogAccounts();renderAccountSyncRuns(accountSyncData.runs);if(sync.status==="rejected")$("account-sync-status").textContent="同步状态读取失败："+sync.reason.message;}catch(e){if(generation===accountsGeneration)$("accounts-status").textContent="加载失败，保留已有账号："+e.message;}}
$("accounts-reload").onclick=accountsLoad;$("accounts-platform").onchange=renderCatalogAccounts;$("accounts-state").onchange=renderCatalogAccounts;$("accounts-search").oninput=renderCatalogAccounts;

function fillWorkAccounts(){syncSelectOptions($("works-account"),accountChoices($("works-platform").value));}
const stamp=x=>x>0?new Date(x*1000).toLocaleString():"—";
const conservative=x=>x>0?fmt(x):"—";
function catalogTraffic(row){if(row.platform==="kuaishou"&&Number.isInteger(row.observed_plays))return fmt(row.observed_plays);if(row.platform!=="xhs")return conservative(row.play_count);const values=[];if(Number.isInteger(row.observed_plays)&&row.observed_plays>=0)values.push(fmt(row.observed_plays)+" 播放");if(Number.isInteger(row.observed_reads)&&row.observed_reads>=0)values.push(fmt(row.observed_reads)+(row.media_type==="video"?" 观看":" 阅读"));if(Number.isInteger(row.observed_impressions)&&row.observed_impressions>=0)values.push(fmt(row.observed_impressions)+" 曝光");if(values.length)return values.join(" / ");return Number.isInteger(row.play_count)&&row.play_count>0?fmt(row.play_count)+" 上游统计（口径待确认）":"暂无流量数据";}

let selectedWork=null,groupOffset=0,groupName="",workDetailGeneration=0;
const WORK_FILTER_TTL=30000;
let workLabelsCache=null,workLabelsAt=0,workLabelsPending=null,workLabelsRevision=0;
function invalidateWorkLabels(){workLabelsRevision++;workLabelsCache=null;workLabelsAt=0;workLabelsPending=null;}
async function readWorkLabels(force=false){
 if(!force&&workLabelsCache&&Date.now()-workLabelsAt<WORK_FILTER_TTL)return workLabelsCache;
 if(!workLabelsPending){
  const revision=workLabelsRevision;
  const pending=request("/api/catalog/work-label-options").then(data=>{
   if(revision===workLabelsRevision){workLabelsCache=data;workLabelsAt=Date.now();}
   return data;
  }).finally(()=>{if(workLabelsPending===pending)workLabelsPending=null;});
  workLabelsPending=pending;
 }
 return workLabelsPending;
}
async function workLabelOptions(generation,force=false){const data=await readWorkLabels(force);if(generation!==worksGeneration)return;for(const [id,values,caption] of [["works-tag",data.tags,"全部标签"],["works-group",data.groups,"全部关联组"]]){syncSelectOptions($(id),[[caption,""],...values.map(v=>[v,v])]);}syncSelectOptions($("work-group-options"),data.groups.map(v=>[v,v]));}
async function loadWorkGroup(reset=false){if(reset){groupName=selectedWork?.content_group||"";groupOffset=0;}if(!groupName)return;const generation=workDetailGeneration;try{const data=await request("/api/catalog/work-group?"+catalogQuery({group:groupName,offset:groupOffset}));if(generation!==workDetailGeneration)return;$("work-group-detail").hidden=false;$("work-group-title").textContent=groupName+" · 各平台最新数据";const box=$("work-group-rows");box.replaceChildren();for(const r of data.rows)tr(box,[platforms[r.platform]||r.platform,accountName(r.account_id),(r.desc||r.item_id).slice(0,100),catalogTraffic(r),...["like_count","comment_count","share_count","collect_count"].map(k=>conservative(r[k])),r.fetched_at||"—"]);if(!data.rows.length)tr(box,["暂无作品","—","—","—","—","—","—","—","—"]);$("work-group-prev").disabled=groupOffset===0;$("work-group-next").disabled=!data.has_more;}catch(e){$("work-label-status").textContent=e.message;}}
$("work-group-open").onclick=()=>loadWorkGroup(true);$("work-group-prev").onclick=()=>{groupOffset=Math.max(0,groupOffset-100);loadWorkGroup();};$("work-group-next").onclick=()=>{groupOffset+=100;loadWorkGroup();};
$("work-label-form").onsubmit=async e=>{e.preventDefault();const row=selectedWork;if(!row)return;const generation=workDetailGeneration;try{const data=await postJSON("/api/catalog/work-labels",{platform:row.platform,account_id:row.account_id,item_id:row.item_id,tags:$("work-tags").value.split(/[,，、]/).map(x=>x.trim()).filter(Boolean),content_group:$("work-group-name").value.trim()});invalidateWorkLabels();if(generation!==workDetailGeneration)return;selectedWork={...row,...data};$("work-tags").value=data.tags.join("，");$("work-group-name").value=data.content_group;$("work-group-open").disabled=!data.content_group;$("work-group-detail").hidden=true;$("work-label-status").textContent="已保存";await worksPage(false);}catch(e){$("work-label-status").textContent=e.message;}};
async function workDetail(row){const generation=++workDetailGeneration;selectedWork=row;$("work-tags").value=(row.tags||[]).join("，");$("work-group-name").value=row.content_group||"";$("work-group-open").disabled=!row.content_group;$("work-group-detail").hidden=true;$("work-label-status").textContent="";$("work-detail").hidden=false;$("work-detail-title").textContent=(row.desc||row.item_id).slice(0,100);const body=$("snapshot-rows");body.replaceChildren();trendRows=[];renderTrend();try{const data=await request("/api/catalog/snapshots?"+catalogQuery({platform:row.platform,account:row.account_id,item:row.item_id}));if(generation!==workDetailGeneration)return;trendRows=data;renderTrend();for(const r of data)tr(body,[new Date(r.observed_at).toLocaleString(),names[r.metric]||r.metric,fmt(r.value),r.source]);if(!data.length)tr(body,["尚无历史快照","—","—","—"]);$("work-detail").scrollIntoView({block:"start"});}catch(e){if(generation===workDetailGeneration)tr(body,[e.message,"—","—","—"]);}}
$("detail-close").onclick=()=>{workDetailGeneration++;selectedWork=null;$("work-detail").hidden=true;};
let catalogHasMore=false;
function publicationLabel(row){switch(row.publication_state){case "scheduled":return "预约待发布"+(row.create_time>0?" · "+stamp(row.create_time):"");case "unconfirmed":return "已到预约时间，待确认发布";case "cancelled":return "已取消预约";case "undated":return "发布时间待核实";default:return stamp(row.create_time);}}
async function worksPage(reset=false,targetOffset=catalogOffset,force=false){const generation=++worksGeneration,offset=reset?0:Math.max(0,targetOffset),box=$("catalog-works"),prev=$("catalog-prev"),next=$("catalog-next");prev.disabled=next.disabled=true;box.setAttribute("aria-busy","true");$("works-status").textContent="加载中…";try{await Promise.all([force||!catalogAccountsAt||Date.now()-catalogAccountsAt>=WORK_FILTER_TTL?refreshCatalogAccounts():Promise.resolve(catalogAccounts),workLabelOptions(generation,force)]);if(generation!==worksGeneration)return;fillWorkAccounts();const data=await request("/api/catalog/works?"+catalogQuery({platform:$("works-platform").value,account:$("works-account").value,q:$("works-search").value.trim(),tag:$("works-tag").value,group:$("works-group").value,sort:$("works-sort").value,offset}));if(generation!==worksGeneration)return;catalogOffset=offset;catalogHasMore=Boolean(data.has_more);box.replaceChildren();for(const row of data.rows){const r=tr(box,[platforms[row.platform],accountName(row.account_id),(row.desc||row.item_id).slice(0,180),publicationLabel(row),...(["scheduled","cancelled","unconfirmed"].includes(row.publication_state)?Array(5).fill("—"):[catalogTraffic(row),...["like_count","comment_count","share_count","collect_count"].map(k=>conservative(row[k]))]),[...(row.tags||[]),row.content_group?"组："+row.content_group:""].filter(Boolean).join(" · ")||"—"]);const title=r.children[2];title.className="work-title";const link=el("button",title.textContent,"catalog-title-button");link.type="button";link.title="查看作品详情与历史快照";link.onclick=()=>workDetail(row);title.replaceChildren(link);}if(!data.rows.length)tr(box,["暂无作品","—","—","—","—","—","—","—","—","—"]); $("catalog-page").textContent="第 "+(catalogOffset/100+1)+" 页";const pending=data.rows.filter(w=>w.publication_state==="scheduled").length,unconfirmed=data.rows.filter(w=>w.publication_state==="unconfirmed").length,cancelled=data.rows.filter(w=>w.publication_state==="cancelled").length,undated=data.rows.filter(w=>w.publication_state==="undated").length;$("works-status").textContent=(data.rows.length-pending-cancelled-unconfirmed)+" 条作品"+(undated?"（含 "+undated+" 条发布时间待核实）":"")+(pending?" · 另有预约待发布 "+pending+" 条":"")+(unconfirmed?" · 待确认发布 "+unconfirmed+" 条":"")+(cancelled?" · 已取消预约 "+cancelled+" 条":"");$("works-advanced-summary").textContent="更多筛选"+([$("works-tag").value,$("works-group").value].filter(Boolean).length?"（"+[$("works-tag").value,$("works-group").value].filter(Boolean).length+"）":"");}catch(e){if(generation===worksGeneration)$("works-status").textContent="加载失败，保留上次结果："+e.message;}finally{if(generation===worksGeneration){prev.disabled=catalogOffset===0;next.disabled=!catalogHasMore;box.removeAttribute("aria-busy");}}}
$("works-platform").onchange=()=>worksPage(true);$("works-account").onchange=()=>worksPage(true);$("works-query").onclick=()=>worksPage(true,0,true);$("works-tag").onchange=()=>worksPage(true);$("works-group").onchange=()=>worksPage(true);$("works-sort").onchange=()=>worksPage(true);$("works-search").addEventListener("keydown",e=>{if(e.key==="Enter"){e.preventDefault();worksPage(true);}});$("works-filter-clear").onclick=()=>{$("works-tag").value="";$("works-group").value="";$("works-advanced").open=false;worksPage(true);};document.addEventListener("click",e=>{const menu=$("works-advanced");if(menu.open&&!menu.contains(e.target))menu.open=false;});document.addEventListener("keydown",e=>{if(e.key==="Escape")$("works-advanced").open=false;});$("catalog-prev").onclick=()=>worksPage(false,catalogOffset-100);$("catalog-next").onclick=()=>worksPage(false,catalogOffset+100);
let loginBusy=false, loginGeneration=0, trendRows=[];
const loginLabels={opening:"正在打开主机登录窗口",waiting:"请在主机浏览器完成登录",verification:"请在主机完成平台安全验证",persisted:"扫码已确认，正在校验登录态",confirmed:"登录流程已完成",expired:"登录超时，请重试",error:"上游登录失败，请检查主机浏览器或原后台日志"};
$("account-add").onclick=()=>{$("login-panel").hidden=false;};
function loginScope(){const enabled=["douyin","xhs","kuaishou"].includes($("login-platform").value);$("login-scope").options[1].disabled=!enabled;if(!enabled)$("login-scope").value="read";}
$("login-platform").onchange=loginScope;loginScope();
$("login-hide").onclick=()=>{$("login-panel").hidden=true;};
async function beginLogin(payload){if(!upstreamReady){$("accounts-status").textContent="CreatorHub 尚未就绪，请查看顶部后台状态";return;}if(loginBusy)return;loginBusy=true;$("login-panel").hidden=false;$("login-start").disabled=true;const generation=++loginGeneration;try{const task=await postJSON("/api/catalog/login-start",payload);$("login-status").textContent=loginLabels.opening;async function poll(){if(generation!==loginGeneration)return;try{const r=await postJSON("/api/catalog/login-poll",{task_id:task.task_id});$("login-status").textContent=r.status==="confirmed"&&r.profile_status==="invalid"?"登录校验未通过，请重试":loginLabels[r.status]||r.status;if(["confirmed","expired","error"].includes(r.status)){loginBusy=false;$("login-start").disabled=false;await accountsLoad();return;}setTimeout(poll,1500);}catch(e){$("login-status").textContent=e.message;loginBusy=false;$("login-start").disabled=false;}}poll();}catch(e){$("login-status").textContent=e.message;loginBusy=false;$("login-start").disabled=false;}}
$("login-start").onclick=()=>beginLogin({platform:$("login-platform").value,scope:$("login-scope").value});
$("meta-close").onclick=()=>{$("account-meta-form").hidden=true;};
$("account-meta-form").onsubmit=async e=>{e.preventDefault();try{await postJSON("/api/catalog/account-meta",{account_id:Number($("meta-id").value),alias:$("meta-alias").value,group_name:$("meta-group").value});$("account-meta-form").hidden=true;await accountsLoad();}catch(e){$("accounts-status").textContent=e.message;}};
function renderTrend(){const box=$("trend-chart");box.replaceChildren();const rows=trendRows.filter(r=>r.metric===$("trend-metric").value).sort((a,b)=>a.observed_at.localeCompare(b.observed_at));const known=rows.filter(r=>r.value!==null&&Number.isFinite(Number(r.value)));$("trend-summary").textContent=known.length+" 个有效观测 / "+rows.length+" 个快照";if(!known.length){box.append(el("p","暂无有效观测","muted"));return;}const ns="http://www.w3.org/2000/svg";const svg=document.createElementNS(ns,"svg");svg.setAttribute("viewBox","0 0 720 200");svg.setAttribute("width","100%");svg.setAttribute("role","img");svg.setAttribute("aria-label",names[$("trend-metric").value]+"历史趋势");const times=rows.map(r=>Date.parse(r.observed_at));const lo=Math.min(...times),hi=Math.max(...times);const ymax=Math.max(1,...known.map(r=>Number(r.value)));const x=t=>hi===lo?370:64+(t-lo)/(hi-lo)*630;const y=v=>168-Number(v)/ymax*140;function add(tag,attrs,text){const node=document.createElementNS(ns,tag);for(const [k,v] of Object.entries(attrs))node.setAttribute(k,String(v));if(text!==undefined)node.textContent=text;svg.append(node);return node;}for(let i=0;i<=4;i++){const value=ymax*i/4;add("line",{x1:64,y1:y(value),x2:694,y2:y(value),stroke:"currentColor","stroke-opacity":0.16});add("text",{x:57,y:y(value)+4,"text-anchor":"end","font-size":11,fill:"currentColor"},Intl.NumberFormat("zh-CN",{notation:"compact",maximumFractionDigits:1}).format(value));}let previous=null;for(const r of rows){if(r.value===null||!Number.isFinite(Number(r.value))){previous=null;continue;}const px=x(Date.parse(r.observed_at)),py=y(r.value);if(previous&&previous.source===r.source)add("line",{x1:previous.x,y1:previous.y,x2:px,y2:py,stroke:"var(--accent)","stroke-width":2});const dot=add("circle",{cx:px,cy:py,r:3,fill:"var(--accent)"});const tip=document.createElementNS(ns,"title");tip.textContent=new Date(r.observed_at).toLocaleString()+" · "+fmt(r.value);dot.append(tip);previous={x:px,y:py,source:r.source};}add("text",{x:64,y:190,"font-size":11,fill:"currentColor"},new Date(lo).toLocaleDateString());if(hi!==lo)add("text",{x:694,y:190,"text-anchor":"end","font-size":11,fill:"currentColor"},new Date(hi).toLocaleDateString());box.append(svg);}
$("trend-metric").onchange=renderTrend;
$("schedule-platform").replaceChildren(...allPlatformOptions());
for(const id of ["accounts-platform","works-platform"])$(id).replaceChildren(...allPlatformOptions());
for(const id of ["login-platform"])$(id).replaceChildren(...allPlatformOptions(false));
$("trend-metric").replaceChildren(...Object.entries(names).map(([k,v])=>new Option(v,k)));loginScope();
const scheduleLabels={daily:"日报",weekly:"周报",monthly:"月报"};
const scheduleStates={completed:"完成",partial:"部分失败",failed:"失败",running:"执行中",uncertain:"中断 / 未知"};
async function schedulesLoad(){try{await loadScopeAccounts("schedule");const data=await request("/api/schedules");const targets=await readTargets();const chosen=new Set([...$("schedule-targets").querySelectorAll("input:checked")].map(x=>x.value));$("schedule-targets").replaceChildren();for(const t of targets){const label=el("label","");label.className="compact";const check=document.createElement("input");check.type="checkbox";check.value=t.name;check.checked=chosen.has(t.name);label.append(check,document.createTextNode(t.name));$("schedule-targets").append(label);}if(!targets.length)$("schedule-targets").textContent="暂无机器人，请到系统设置 → 消息通知添加。";const box=$("schedule-plans");box.replaceChildren();for(const p of data.plans){const hour=String(Math.floor(p.minute/60)).padStart(2,"0")+":"+String(p.minute%60).padStart(2,"0");const btn=appendAction(box,p,[scheduleLabels[p.frequency],hour+" / "+(p.offset===480?"北京时间":"UTC"+(p.offset>=0?"+":"")+(p.offset/60)),[platforms[p.platform]||"全平台",(p.account?accountName(p.account):"全部账号")].join(" · "),p.targets.join("、")||"仅保存",p.enabled?"启用":"停用"],p.enabled?"停用":"启用",async()=>{if(!p.enabled&&!confirm("启用后将自动调用已配置的 AI 模型，并向选中的机器人发送指标摘要，继续？"))return;await scheduleAction("enable",{id:p.id,enabled:!p.enabled});});const del=el("button","删除");del.onclick=()=>{if(confirm("删除计划？历史报告仍保留。"))scheduleAction("delete",{id:p.id});};btn.parentElement.append(del);}if(!data.plans.length)tr(box,["暂无计划","—","—","—","—","—"]);const runs=$("schedule-runs");runs.replaceChildren();for(const r of data.runs){tr(runs,[new Date(r.created_at).toLocaleString(),new Date(r.period_end).toLocaleString(),scheduleStates[r.status]||r.status,r.detail||"—"]);}if(!data.runs.length)tr(runs,["暂无执行记录","—","—","—"]);}catch(e){$("schedule-status").textContent=e.message;}}
async function scheduleAction(action,payload){try{await postJSON("/api/schedules/"+action,payload);$("schedule-status").textContent="计划已更新";await schedulesLoad();}catch(e){$("schedule-status").textContent=e.message;}}
$("schedule-form").onsubmit=async e=>{e.preventDefault();if(!scopeReady.schedule){$("schedule-status").textContent="账号列表尚未就绪";return;}const button=e.currentTarget.querySelector("button[type=submit]");if(button.disabled)return;button.disabled=true;try{const [h,m]=$("schedule-time").value.split(":").map(Number);await scheduleAction("create",{frequency:$("schedule-frequency").value,offset:Number($("schedule-offset").value),minute:h*60+m,platform:$("schedule-platform").value,account:$("schedule-account").value.trim(),compare:$("schedule-compare").value,targets:[...$("schedule-targets").querySelectorAll("input:checked")].map(x=>x.value)});}finally{button.disabled=false;}};
$("schedule-refresh").onclick=schedulesLoad;
$("upstream-retry").onclick=async()=>{try{await postJSON("/api/upstream/retry",{});$("upstream-message").textContent="已请求重新启动 CreatorHub";$("upstream-retry").hidden=true;}catch(e){$("upstream-message").textContent=e.message;}await status();};
const alertStates={normal:"正常",insufficient:"数据不足",alert:"异常",sent:"已推送",partial:"部分失败",failed:"失败",uncertain:"结果未知",cancelled:"已取消",running:"检测中",sending:"推送中"};
async function alertsLoad(){try{await refreshCatalogAccounts();syncSelectOptions($("alert-account"),accountChoices("","选择账号"));const chosen=new Set([...$("alert-targets").querySelectorAll("input:checked")].map(x=>x.value));const targets=await readTargets();const targetBox=$("alert-targets");targetBox.replaceChildren(el("span","推送目标（不选则仅记录）","muted"));for(const t of targets){const label=el("label","","compact");const check=document.createElement("input");check.type="checkbox";check.value=t.name;check.checked=chosen.has(t.name);label.append(check,document.createTextNode(t.name));targetBox.append(label);}const data=await request("/api/alerts"),box=$("alert-rules");box.replaceChildren();const label=(p)=>{const a=catalogAccounts.find(x=>x.id===p.account_id&&x.platform===p.platform);return (platforms[p.platform]||p.platform)+" · "+(a?accountLabel(a):p.account_id);};for(const p of data.plans){const b=appendAction(box,p,[label(p),names[p.metric],p.threshold+"%",p.minimum,p.targets.join("、")||"仅记录",p.enabled?"启用":"停用"],p.enabled?"停用":"启用",()=>alertAction("enable",{id:p.id,enabled:!p.enabled}));const del=el("button","删除");del.onclick=()=>{if(confirm("删除异常规则？历史记录仍保留。"))alertAction("delete",{id:p.id});};b.parentElement.append(del);}if(!data.plans.length)tr(box,["暂无规则","—","—","—","—","—","—"]);const runs=$("alert-runs");runs.replaceChildren();for(const r of data.runs){const e=r.evidence;tr(runs,[new Date(r.period_end).toLocaleString(),label(r.config),names[r.config.metric],fmt(e.current??null)+" / "+fmt(e.previous??null),e.percent==null?"—":e.percent+"%",e.matched==null?"—":e.matched+"/"+e.total,alertStates[r.status]||r.status,r.detail||"—"]);}if(!data.runs.length)tr(runs,["暂无记录","—","—","—","—","—","—","—"]);}catch(e){$("alert-status").textContent=e.message;}}
async function alertAction(action,payload){try{await postJSON("/api/alerts/"+action,payload);await alertsLoad();$("alert-status").textContent="已保存";}catch(e){$("alert-status").textContent=e.message;}}
$("alert-form").onsubmit=async e=>{e.preventDefault();await alertAction("create",{account_id:Number($("alert-account").value),metric:$("alert-metric").value,threshold:Number($("alert-threshold").value),minimum:Number($("alert-minimum").value),offset:Number($("alert-offset").value),targets:[...$("alert-targets").querySelectorAll("input:checked")].map(x=>x.value)});};
$("alert-reload").onclick=alertsLoad;
const activePolls=new Set();
function visibleView(id){return !document.hidden&&!nativeMode&&!$(id).closest("[hidden]");}
function pollVisible(){if(document.hidden)return;if(visibleView("view-logs-view"))logLoad();if(visibleView("view-inbox-view")){inboxCachedRefresh();inboxStatusRefresh();}status();refreshReport();if(visibleView("view-settings-view")&&settingsPane==="network")networkStatusTick();if(visibleView("view-settings-view")&&settingsPane==="model")sharedAIStatus();if(visibleView("view-notify-view")&&notifyPane==="feishu"&&$("dm-history").open)dmLog();if(visibleView("view-comments-view"))commentsLoad();if(visibleView("view-interaction-view"))interactionLoad();if(visibleView("view-account-list"))loadAccountSyncRuns();}
const initialWorkbenchURL=location.href;
setReportPeriod("total");load();reportAccountOptions();status().then(()=>{
 if(location.href!==initialWorkbenchURL)return;
 // Keep the historical notification entry as an alias, never a second page.
 const url=new URL(location.href);
 if(!url.hash&&url.searchParams.get("view")==="notify-view"){
  url.searchParams.delete("view");url.hash="settings/notifications";history.replaceState(null,"",url);
 }
 if(location.hash)restoreWorkspaceRoute();
});
setInterval(()=>{if(!document.hidden)status();},5000);
setInterval(()=>{if(visibleView("view-settings-view")&&settingsPane==="model")sharedAIStatus();},10000);
setInterval(()=>{if(visibleView("view-notify-view")&&notifyPane==="feishu"&&$("dm-history").open)dmLog();},30000);
setInterval(()=>{if(visibleView("view-account-list"))loadAccountSyncRuns();},15000);
document.addEventListener("visibilitychange",()=>{if(!document.hidden)pollVisible();});

