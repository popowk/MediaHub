let inboxAccounts=[],inboxConvs=[],inboxConv="",inboxGeneration=0,inboxBusy=false,inboxReading=false,inboxListGeneration=0,inboxAccountGeneration=0,inboxDrafts=new Map(),inboxKeys=new Map(),inboxReplyGeneration=0,inboxSelectedAccount=0,inboxSearchTimer=null,inboxArchived=false,inboxCanReply=false,inboxListFingerprint=null,inboxMessageFingerprint=null;
const inboxScope=()=>$("inbox-account").value;
const inboxAccount=()=>inboxScope()==="all"?inboxSelectedAccount:Number(inboxScope());
const inboxSame=c=>c.account_id===inboxAccount()&&c.conv_id===inboxConv;
const inboxListScope=()=>JSON.stringify([inboxScope(),$("inbox-search").value.trim(),$("inbox-unread-only").checked,$("inbox-archive-only").checked,$("inbox-leads-only").checked]);
let inboxListRead=null,inboxDirectoryRead=null;
function readInboxAccounts(){
 if(!inboxDirectoryRead){const pending=request("/api/inbox/accounts").then(rows=>rows.filter(a=>a.platform!=="kuaishou")).finally(()=>{if(inboxDirectoryRead===pending)inboxDirectoryRead=null;});inboxDirectoryRead=pending;}
 return inboxDirectoryRead;
}
function cancelInboxList(){inboxListGeneration++;inboxListRead?.abort();inboxListRead=null;$("inbox-conversations").setAttribute("aria-busy","false");}
function inboxInvalidateList(){cancelInboxList();inboxListFingerprint=null;inboxConvs=[];$("inbox-conversations").replaceChildren(el("p","正在筛选会话…","muted"));}
const inboxContext=()=>inboxAccount()+"|"+inboxConv;
function inboxRememberDraft(){if(!inboxConv)return;const context=inboxContext(),value=$("inbox-text").value;if(value.trim())inboxDrafts.set(context,value);else inboxDrafts.delete(context);}
const inboxStamp=t=>Number.isFinite(t)&&t>0?new Date(t*1000).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false}):"";
function inboxActions(){const active=inboxAccounts.some(a=>a.id===inboxAccount()&&a.status==="active"&&a.supported!==false),selected=!!inboxConv,channelReply=inboxCanReply&&inboxAccounts.some(a=>a.id===inboxAccount()&&a.platform==="shipinhao"&&a.status==="active"),preview=inboxAccounts.some(a=>a.id===inboxAccount()&&a.experimental===true),previewActive=preview&&inboxAccounts.some(a=>a.id===inboxAccount()&&a.status==="active");
 setChanged($("inbox-sync-now"),"disabled",inboxBusy||!(inboxScope()==="all"?inboxAccounts.some(a=>a.status==="active"&&a.supported!==false):active||previewActive));setChanged($("inbox-history"),"disabled",inboxBusy||!active||!selected||inboxArchived);setChanged($("inbox-mark-read"),"disabled",inboxBusy||!selected||preview||inboxArchived);setChanged($("inbox-limit"),"disabled",false);setChanged($("inbox-send"),"disabled",inboxBusy||!(inboxCanReply&&(active||channelReply))||!selected||inboxArchived||!$("inbox-text").value.trim());setChanged($("inbox-text"),"disabled",inboxBusy||!(inboxCanReply&&(active||channelReply))||!selected||inboxArchived);setChanged($("inbox-account"),"disabled",inboxBusy);setChanged($("inbox-archive-only"),"disabled",inboxBusy);setChanged($("inbox-leads-only"),"disabled",inboxBusy);
}
async function inboxCopyPhone(number,button){if(!/^1[3-9][0-9]{9}$/.test(number))return;try{if(!navigator.clipboard)throw Error("clipboard");await navigator.clipboard.writeText(number);button.textContent="已复制";}catch(_){const field=document.createElement("textarea");field.value=number;field.readOnly=true;field.style.position="fixed";field.style.opacity="0";document.body.append(field);field.select();try{button.textContent=document.execCommand("copy")?"已复制":"复制失败";}catch(_){button.textContent="复制失败";}finally{field.remove();}}}
function inboxContactPhones(phones=[]){const node=$("inbox-contact-phones"),key=JSON.stringify(phones);if(node.dataset.key===key)return;node.dataset.key=key;node.replaceChildren();node.hidden=!phones.length;if(!phones.length)return;node.append(el("span","当前消息中的手机号："));for(const p of phones){const item=el("span",p.number+"（"+(p.region||"归属地未知")+"） ","small");const b=el("button","复制","");b.type="button";b.setAttribute("aria-label","复制手机号");b.onclick=()=>inboxCopyPhone(p.number,b);item.append(b);node.append(item);}}
function inboxResetThread(){inboxContactPhones();inboxGeneration++;inboxReplyGeneration++;inboxMessageFingerprint=null;$("inbox-reply-status").hidden=true;$("inbox-reply-status").dataset.state="";$("inbox-reply-status").textContent="";inboxConv="";inboxSelectedAccount=0;inboxArchived=false;inboxCanReply=false;$("inbox-peer").textContent="选择会话";$("inbox-thread").replaceChildren();$("inbox-thread-status").textContent="";$("inbox-text").value="";inboxActions();}
let inboxUnreadPending=false;
const inboxPollRead={pending:null,saving:false},inboxDouyinRead={pending:null,saving:false};
// A settings write invalidates any older GET. Coalesce concurrent reads,
// then fetch authoritative settings after the invalidated read completes.
async function inboxGlobalStatus(state,url,render,failed){
 if(state.saving)return;
 if(state.pending){
  const previous=state.pending;await previous.done;
  if(previous.invalidated)return inboxGlobalStatus(state,url,render,failed);
  return;
 }
 const token={invalidated:false};let finish;
 token.done=new Promise(resolve=>{finish=resolve;});
 state.pending=token;
 const current=()=>!token.invalidated&&!state.saving;
 try{const data=await request(url);if(current())render(data);}
 catch(e){if(current())failed(e);}
 finally{state.pending=null;finish();}
}
function inboxBeginSettingsWrite(state){
 if(state.saving)return false;
 state.saving=true;if(state.pending)state.pending.invalidated=true;
 return true;
}
const inboxReceiveFlags={poll:null,douyin:null,xhs:null};
function inboxReceiveSummary(){
 const enabled=[];
 if(inboxReceiveFlags.poll===true)enabled.push("自动收取");
 if(inboxReceiveFlags.douyin===true)enabled.push("抖音实时");
 if(inboxReceiveFlags.xhs===true)enabled.push("小红书实时");
 const unknown=Object.values(inboxReceiveFlags).some(v=>v===null);
 setChanged($("inbox-receive-summary"),"textContent",enabled.length?enabled.join(" · ")+(unknown?" · 部分待确认":""):unknown?"部分状态待确认":"自动接收已关闭");
}
function inboxStatusRefresh(){return Promise.all([inboxPollStatus(),inboxRealtimeStatus()]);}
const inboxPollStates={collected:"已同步",empty:"未返回会话",deferred:"等待采集间隔",history_only:"已执行独立历史补拉",rate_limited:"平台频率限制",syncing:"同步中",busy:"已有采集任务",login_required:"需重新登录",verification_required:"需平台验证",unsupported:"平台不支持",not_captured:"未捕获会话数据，请核对平台登录及私信入口",unavailable:"后台未就绪",uncertain:"结果待确认",upstream_error:"采集失败",invalid_response:"响应异常",disabled:"已停用"};
function inboxDiagnostic(a){const names={navigate:"打开私信页","get-finder-username":"识别视频号账号","get-history-msg":"读取历史消息","get-new-msg":"读取最新消息","get-session-info":"读取会话信息",normalize:"整理消息"};return (names[a.stage]?" · "+names[a.stage]:"")+(Number.isInteger(a.remote_http)?" · 平台 HTTP "+a.remote_http:"")+(Number.isInteger(a.business_code)?" · 业务码 "+a.business_code:"");}
function inboxPollStatus(){return inboxGlobalStatus(inboxPollRead,"/api/inbox-sync",data=>{inboxReceiveFlags.poll=!!data.enabled;inboxReceiveSummary();$("inbox-auto").checked=!!data.enabled;$("inbox-interval").value=String(data.minutes);$("inbox-auto").disabled=false;$("inbox-interval").disabled=!data.enabled;$("inbox-channels-auto").checked=!!data.channels_enabled;$("inbox-channels-auto").disabled=!data.enabled;const live=data.channels_live||{},ls=live.state,reasons={disabled:"已关闭",guard:"平台保护暂缓",closed:"页面已关闭",navigation:"页面已离开私信",platform_error:"平台响应异常",identity_changed:"登录账号变化",shutdown:"监听已结束",response_overflow:"响应积压，等待补收",response_idle:"长期无原生响应，等待恢复",rotation:"监听名额轮换，保留定时补收",network_error:"网络异常，等待受控恢复",page_crashed:"浏览器页面崩溃",local_read_error:"响应读取或入库失败，等待补收"};let liveText=!data.enabled||!data.channels_enabled?"已关闭":ls==="observing"?(live.last_response?"已观察原生消息响应":"后台页监听中，尚无原生响应"):ls==="stopped"?(reasons[live.reason]||"监听已停止"):ls==="stale"?"监听状态已过期":"等待后台监听页面";if(ls==="observing"){liveText+=" · 账号 "+accountName(String(live.account_id));if(live.last_response)liveText+=" · 最近响应 "+inboxStamp(live.last_response);if(live.last_message)liveText+=" · 最近新消息 "+inboxStamp(live.last_message);if(live.last_nontext_count>0)liveText+=" · 最近响应非文本/空正文 "+live.last_nontext_count+" 条";if(live.last_session_response)liveText+=" · 会话更新 "+inboxStamp(live.last_session_response);if(live.last_history_response)liveText+=" · 原生历史响应 "+inboxStamp(live.last_history_response);if(Array.isArray(live.last_message_types)&&live.last_message_types.length){const labels={text:"文本",greeting:"打招呼",nontext:"未知非文本"};liveText+=" · 最近消息类型 "+live.last_message_types.map(t=>labels[t]||t.replace("nontext/type:","未知类型 ")).join(" / ")+(live.last_message_types_at?"（"+inboxStamp(live.last_message_types_at)+"）":"");}}$("inbox-channels-live-status").textContent=liveText+(data.enabled&&data.channels_enabled?" · 5分钟补收":"");const a=(data.accounts||[]).find(x=>x.account_id===inboxAccount());$("inbox-poll-status").textContent=(!data.enabled?"后台自动收取已关闭":data.running?"后台同步中":"后台自动收取已启用")+(a?" · "+(inboxPollStates[a.state]||"待检查")+inboxDiagnostic(a)+(a.finished?" · 最近 "+inboxStamp(a.finished):"")+(a.history_checked?" · 补拉 "+a.history_checked+" 个会话 / "+(a.history_fetched||0)+" 条消息":"")+(a.history_deferred?" · 历史采集暂缓":"")+(a.history_failed?" · 历史采集异常":"")+(a.partial?" · 本轮采集范围有限":"")+(a.under_ten?" · "+a.under_ten+" 个会话本轮不足10条":"")+(a.next_due&&data.enabled?" · 下次自动 "+inboxStamp(a.next_due):"")+(a.platform==="shipinhao"&&a.manual_next_due?" · 手动"+(a.manual_next_due<=Date.now()/1000?"可同步":"可重试 "+inboxStamp(a.manual_next_due)):""):"");},e=>{inboxReceiveFlags.poll=null;inboxReceiveSummary();$("inbox-auto").disabled=true;$("inbox-interval").disabled=true;$("inbox-channels-auto").disabled=true;$("inbox-poll-status").textContent="自动收取状态读取失败："+e.message;});}
async function inboxPollConfigure(){if(!inboxBeginSettingsWrite(inboxPollRead))return;$("inbox-auto").disabled=true;$("inbox-interval").disabled=true;$("inbox-channels-auto").disabled=true;let error="";try{await postJSON("/api/inbox-sync/configure",{enabled:$("inbox-auto").checked,minutes:Number($("inbox-interval").value),channels_enabled:$("inbox-channels-auto").checked});}catch(e){error=e.message;}finally{inboxPollRead.saving=false;await inboxPollStatus();if(error)$("inbox-poll-status").textContent="保存失败："+error;}}
$("inbox-auto").onchange=inboxPollConfigure;$("inbox-interval").onchange=inboxPollConfigure;$("inbox-channels-auto").onchange=()=>{if($("inbox-channels-auto").checked&&!confirm("视频号自动收取仍属试验性：成功采集后最多保留一个后台私信页，监听网页自身的新消息响应，正常每5分钟补收；失败或平台限制时延长间隔，不自动回复。开启？")){$("inbox-channels-auto").checked=false;return;}inboxPollConfigure();};
function inboxAccountLabel(a){return (platforms[a.platform]||a.platform)+" · "+a.name+(a.experimental===true?"（试验性收发）":a.supported===false?"（未支持）":a.status!=="active"?"（需登录）":"")+(a.unread>0?" · "+a.unread+" 未读":"");}
let inboxUnreadBaseline=null,inboxDesktopEnabled=false;
function inboxDesktopButton(){const button=$("inbox-desktop");setChanged(button,"hidden",!networkConfigurable||!("Notification" in window)||!window.isSecureContext);setChanged(button,"textContent",inboxDesktopEnabled?"关闭桌面提醒":"开启桌面提醒");}
$("inbox-desktop").onclick=async()=>{if(inboxDesktopEnabled){inboxDesktopEnabled=false;inboxDesktopButton();return;}try{inboxDesktopEnabled=(await Notification.requestPermission())==="granted";inboxUnreadBaseline=null;inboxDesktopButton();if(!inboxDesktopEnabled)$("inbox-status").textContent="浏览器未授予通知权限";}catch(_){$("inbox-status").textContent="当前浏览器不支持桌面提醒";}};
function inboxUnreadSummary(rows){const known=rows.filter(a=>a.supported!==false&&Number.isInteger(a.unread)),sum=known.reduce((n,a)=>n+a.unread,0),nav=$("inbox-nav-unread");setChanged($("inbox-unread-total"),"textContent",known.length?"支持账号本地未读："+sum+" 条":"本地未读统计暂不可用");setChanged(nav,"hidden",!known.length||sum===0);setChanged(nav,"textContent",sum>99?"99+":String(sum));const next=new Map(known.map(a=>[String(a.id),a.unread]));if(inboxUnreadBaseline&&inboxDesktopEnabled&&"Notification" in window&&Notification.permission==="granted"&&(document.hidden||!visibleView("view-inbox-view"))){let increased=0;for(const [id,count] of next){const before=inboxUnreadBaseline.get(id);if(before!==undefined&&count>before)increased+=count-before;}if(increased){try{const note=new Notification("MediaHub 私信提醒",{body:"本地未读消息增加 "+increased+" 条，请打开私信管理查看。",tag:"mediahub-inbox-unread"});note.onclick=()=>{window.focus();go("inbox-view");note.close();};}catch(_){}}}inboxUnreadBaseline=known.length?next:null;inboxDesktopButton();}
// Reuse the original CreatorHub EventSource API. XHS subscriptions only
// consume events from its resident page; they do not open another platform socket.
const inboxNativeStreams=new Map(),inboxNativeRetryAt=new Map();
const INBOX_NATIVE_RETRY_MS=60000;
function inboxCloseNativeStreams(){for(const stream of inboxNativeStreams.values())stream.close();inboxNativeStreams.clear();}
let inboxNativeEventTimer=null,inboxNativeDirty=false,inboxNativeUnreadDirty=false,inboxNativeThreadDirty=false;
function inboxNativeEvent(account,event){
 if(!event||event.account_id!==account||typeof event.conv_id!=="string"||!["message","unread"].includes(event.type))return;
 inboxNativeDirty=true;inboxNativeUnreadDirty=true;
 if(account===inboxAccount()&&event.conv_id===inboxConv)inboxNativeThreadDirty=true;
 if(inboxNativeEventTimer===null)inboxNativeEventTimer=setTimeout(inboxFlushNativeEvents,100);
}
async function inboxFlushNativeEvents(){
 inboxNativeEventTimer=null;
 if(!inboxNativeDirty&&!inboxNativeUnreadDirty)return;
 const tasks=[];
 // Global unread badges must not wait for a slow history fetch or send.
 // All refreshes below read local data; no extra platform calls.
 if(inboxNativeUnreadDirty&&!inboxUnreadPending){
  inboxNativeUnreadDirty=false;tasks.push(inboxUnreadRefresh());
 }
 if(inboxNativeDirty&&!inboxBusy&&!inboxReading){
  const thread=inboxNativeThreadDirty;
  inboxNativeDirty=false;inboxNativeThreadDirty=false;
  if(visibleView("view-inbox-view"))tasks.push(inboxCachedRefresh({thread,reply:false}));
 }
 await Promise.all(tasks);
 if((inboxNativeDirty||inboxNativeUnreadDirty)&&inboxNativeEventTimer===null)inboxNativeEventTimer=setTimeout(inboxFlushNativeEvents,inboxBusy||inboxReading||inboxUnreadPending?500:100);
}
function inboxNativeSubscriptions(rows){
 if(!networkConfigurable||nativeMode||!("EventSource" in window)){inboxCloseNativeStreams();return;}
 const active=rows.filter(a=>a.platform==="xhs"&&a.status==="active");
 const selected=inboxAccount();
 const ordered=[...active.filter(a=>a.id===selected),...active.filter(a=>a.id!==selected)];
 const wanted=new Set(ordered.slice(0,2).map(a=>a.id));
 const activeIds=new Set(active.map(a=>a.id)),now=Date.now();
 for(const [id,retry] of inboxNativeRetryAt)if(!activeIds.has(id)||retry<=now)inboxNativeRetryAt.delete(id);
 for(const [id,stream] of inboxNativeStreams)if(!wanted.has(id)){stream.close();inboxNativeStreams.delete(id);}
 for(const id of wanted){
  if(inboxNativeStreams.has(id)||(inboxNativeRetryAt.get(id)||0)>Date.now())continue;
  inboxNativeRetryAt.delete(id);
  const stream=new EventSource("/creatorhub/api/dm/stream?"+new URLSearchParams({account_id:id}));
  stream.onmessage=e=>{if(inboxNativeStreams.get(id)!==stream)return;try{inboxNativeEvent(id,JSON.parse(e.data));}catch(_){}};
  const retire=()=>{if(inboxNativeStreams.get(id)!==stream)return;stream.close();inboxNativeStreams.delete(id);inboxNativeRetryAt.set(id,Date.now()+INBOX_NATIVE_RETRY_MS);inboxNativeDirty=true;inboxNativeUnreadDirty=true;if(id===inboxAccount())inboxNativeThreadDirty=true;if(inboxNativeEventTimer===null)inboxNativeEventTimer=setTimeout(inboxFlushNativeEvents,100);};
  stream.addEventListener("superseded",retire);
  stream.onerror=()=>{if(stream.readyState===2)retire();};
  stream.addEventListener("ready",()=>{if(inboxNativeStreams.get(id)!==stream)return;inboxNativeDirty=true;inboxNativeUnreadDirty=true;if(id===inboxAccount())inboxNativeThreadDirty=true;if(inboxNativeEventTimer===null)inboxNativeEventTimer=setTimeout(inboxFlushNativeEvents,100);});
  inboxNativeStreams.set(id,stream);
 }
}
async function inboxUnreadRefresh(){if(!networkConfigurable||inboxUnreadPending)return;inboxUnreadPending=true;const seq=inboxAccountGeneration;try{const rows=await readInboxAccounts();if(seq!==inboxAccountGeneration)return;if(inboxAccounts.length){inboxAccounts=rows;inboxActions();}inboxNativeSubscriptions(rows);inboxUnreadSummary(rows);const map=new Map(rows.map(a=>[String(a.id),a]));for(const option of $("inbox-account").options){const a=map.get(option.value);if(a)setChanged(option,"textContent",inboxAccountLabel(a));}}catch(_){}finally{inboxUnreadPending=false;}}
let inboxXhsRealtimePending=null,inboxXhsRealtimeSaving=false;
function inboxXhsStatusScope(){const account=inboxAccount();return inboxAccounts.some(a=>a.id===account&&a.platform==="xhs")?String(account):"all";}
async function inboxXhsRealtimeStatus(){
 if(inboxXhsRealtimeSaving)return;
 const scope=inboxXhsStatusScope();
 if(inboxXhsRealtimePending){
  const previous=inboxXhsRealtimePending;
  await previous.done;
  // A different account or a settings write must get a fresh read.
  if(previous.scope===scope&&!previous.invalidated&&scope===inboxXhsStatusScope())return;
  return inboxXhsRealtimeStatus();
 }
 const token={scope,invalidated:false};let finish;
 token.done=new Promise(resolve=>{finish=resolve;});
 inboxXhsRealtimePending=token;
 const current=()=>!token.invalidated&&!inboxXhsRealtimeSaving&&scope===inboxXhsStatusScope();
 try{
  const data=await request("/api/inbox-xhs-realtime"+(scope!=="all"?"?"+new URLSearchParams({account:scope}):""));
  if(!current())return;
  inboxReceiveFlags.xhs=data.enabled===true;inboxReceiveSummary();
  $("inbox-xhs-realtime").checked=data.enabled===true;
  $("inbox-xhs-realtime").disabled=false;
  const states={waiting:"等待后台监听",connecting:"正在连接",connected:"已连接",reconnecting:"重新连接中",logged_out:"需登录小红书网页端",polling:"定时补收",fallback:"实时通道暂不可用"};
  $("inbox-xhs-realtime-status").textContent=data.enabled?(data.account?(data.account.connected?"已连接":states[data.account.state]||"等待连接"):"已启用，等待后台监听"):"实时接收已关闭";
  if(data.enabled&&data.account){const a=data.account;$("inbox-xhs-realtime-status").textContent+=(a.last_event?" · 最近推送 "+inboxStamp(a.last_event):" · 尚无推送记录")+(a.last_push_read?" · 推送收取 "+inboxStamp(a.last_push_read):"")+(a.last_poll?" · 最近收取 "+inboxStamp(a.last_poll):"");}
  if(data.auto_reply_enabled)$("inbox-xhs-realtime-status").textContent+=" · 原版自动回复已开启";
 }catch(e){if(current()){inboxReceiveFlags.xhs=null;inboxReceiveSummary();$("inbox-xhs-realtime").disabled=true;$("inbox-xhs-realtime-status").textContent="小红书实时状态不可用："+e.message;}}
 finally{inboxXhsRealtimePending=null;finish();}
}
$("inbox-xhs-realtime").onchange=async()=>{
 if(inboxXhsRealtimeSaving)return;
 inboxXhsRealtimeSaving=true;if(inboxXhsRealtimePending)inboxXhsRealtimePending.invalidated=true;const enabled=$("inbox-xhs-realtime").checked;$("inbox-xhs-realtime").disabled=true;let error="";
 try{await postJSON("/api/inbox-xhs-realtime",{enabled});}catch(e){error=e.message;}
 finally{inboxXhsRealtimeSaving=false;await inboxXhsRealtimeStatus();if(error)$("inbox-xhs-realtime-status").textContent="保存失败："+error;}
};
function inboxDouyinRealtimeStatus(){return inboxGlobalStatus(inboxDouyinRead,"/api/inbox-realtime",data=>{inboxReceiveFlags.douyin=!!data.enabled;inboxReceiveSummary();$("inbox-realtime").checked=!!data.enabled;$("inbox-realtime").disabled=false;const a=(data.accounts||[]).find(x=>x.account_id===inboxAccount()),labels={connecting:"正在订阅",subscribed:"已订阅，等待平台消息",receiving:"已收到事件",fallback:"实时通道暂不可用",waiting:"等待监听名额"};$("inbox-realtime-status").textContent=data.enabled?(a?(labels[a.state]||"待连接")+(a.last_event?" · 最近事件 "+inboxStamp(a.last_event):"")+(a.last_heartbeat?" · 本地连接心跳 "+inboxStamp(a.last_heartbeat):"")+(a.notification_priority?" · 通知优先":""):"已启用，等待后台订阅")+(Number.isInteger(data.eligible_count)?" · 监听名额 "+data.allocated_count+"/"+data.eligible_count+"（上限 "+data.limit+"）":" · 最多 "+data.limit+" 个抖音账号"):"实时接收已关闭";},e=>{inboxReceiveFlags.douyin=null;inboxReceiveSummary();$("inbox-realtime").disabled=true;$("inbox-realtime-status").textContent="实时状态读取失败："+e.message;});}
function inboxRealtimeStatus(){return Promise.all([inboxDouyinRealtimeStatus(),inboxXhsRealtimeStatus()]);}
$("inbox-realtime").onchange=async()=>{if(!inboxBeginSettingsWrite(inboxDouyinRead))return;const enabled=$("inbox-realtime").checked;$("inbox-realtime").disabled=true;let error="";try{await postJSON("/api/inbox-realtime",{enabled});}catch(e){error=e.message;}finally{inboxDouyinRead.saving=false;await inboxDouyinRealtimeStatus();if(error)$("inbox-realtime-status").textContent="保存失败："+error;}};
async function inboxLoad(){const seq=++inboxAccountGeneration;try{const rows=await readInboxAccounts();if(seq!==inboxAccountGeneration)return;inboxAccounts=rows;inboxNativeSubscriptions(rows);inboxUnreadSummary(rows);const old=$("inbox-account").value;$("inbox-account").replaceChildren(new Option("全部支持账号","all"),...rows.map(a=>{const option=new Option(inboxAccountLabel(a),String(a.id));option.disabled=a.supported===false&&!a.experimental;return option;}));if(old==="all"||rows.some(a=>String(a.id)===old&&(a.supported!==false||a.experimental===true)))$("inbox-account").value=old;else{inboxResetThread();$("inbox-account").value="all";}inboxActions();await inboxList();await inboxStatusRefresh();}catch(e){$("inbox-status").textContent=e.message;}}
async function inboxList(){const scope=inboxScope(),search=$("inbox-search").value.trim(),unread=$("inbox-unread-only").checked?"1":"0",archived=$("inbox-archive-only").checked?"1":"0",leads=$("inbox-leads-only").checked?"1":"0",listScope=inboxListScope();cancelInboxList();const seq=inboxListGeneration,box=$("inbox-conversations");if(!scope){box.replaceChildren();return;}const controller=new AbortController();inboxListRead=controller;box.setAttribute("aria-busy","true");try{const rows=await request("/api/inbox/aggregate?"+new URLSearchParams({account:scope,search,unread,archived,leads}),{signal:controller.signal});if(seq!==inboxListGeneration||listScope!==inboxListScope())return;const fingerprint=JSON.stringify([listScope,inboxAccount(),inboxConv,rows]);if(fingerprint===inboxListFingerprint)return rows;inboxListFingerprint=fingerprint;const focused=box.contains(document.activeElement)?inboxConvs[[...box.querySelectorAll("button")].indexOf(document.activeElement)]:null,oldTop=box.scrollTop;inboxConvs=rows;box.replaceChildren();let restoreFocus=null;for(const c of rows){const b=el("button","","inbox-conversation");if(focused&&c.account_id===focused.account_id&&c.conv_id===focused.conv_id)restoreFocus=b;b.type="button";b.setAttribute("aria-pressed",String(inboxSame(c)));const heading=el("strong",c.peer_nickname||"未知联系人","inbox-conversation-name");if(c.unread_count>0){const badge=el("span",c.unread_count>99?"99+":String(c.unread_count),"inbox-conversation-badge");badge.setAttribute("aria-label",c.unread_count+" 条未读消息");heading.append(badge);}b.append(heading,el("span",(platforms[c.platform]||c.platform)+" · "+c.account_name+(c.archived?" · 本地历史":""),"inbox-meta"),el("span",c.last_text||"非文本消息","small muted"),el("span",inboxStamp(c.last_time),"inbox-meta"));b.onclick=()=>{if(listScope===inboxListScope())inboxOpen(c);};box.append(b);}if(!rows.length)box.append(el("p",archived==="1"?"暂无匹配的本地历史会话":search||unread==="1"||leads==="1"?"暂无匹配会话":"暂无会话，请等待后台同步","muted"));box.scrollTop=oldTop;restoreFocus?.focus({preventScroll:true});if(!inboxBusy)$("inbox-status").textContent=rows.length+(rows.length===200?"+":"")+" 个会话";return rows;}catch(e){if(seq===inboxListGeneration&&!controller.signal.aborted)$("inbox-status").textContent="会话读取失败："+e.message;}finally{if(inboxListRead===controller){inboxListRead=null;box.setAttribute("aria-busy","false");}}}
async function inboxMessages(){const account=inboxAccount(),conv=inboxConv,seq=++inboxGeneration;if(!conv)return;try{const data=await request("/api/inbox/messages?"+new URLSearchParams({account,conv,limit:$("inbox-limit").value}));if(seq!==inboxGeneration||account!==inboxAccount()||conv!==inboxConv)return;const box=$("inbox-thread");if(data.archived){if(!inboxArchived)inboxReplyGeneration++;inboxArchived=true;inboxActions();$("inbox-reply-status").hidden=true;$("inbox-thread-status").textContent="本地历史，仅供查看；当前平台会话不可用。";}inboxContactPhones(Array.isArray(data.contact_phones)?data.contact_phones:[]);if(data.peer_nickname){const selected=inboxConvs.find(c=>c.account_id===account&&c.conv_id===conv);if(selected)$("inbox-peer").textContent=data.peer_nickname+" · "+selected.account_name;}const fingerprint=JSON.stringify([account,conv,data.messages]);if(fingerprint!==inboxMessageFingerprint){inboxMessageFingerprint=fingerprint;const nearBottom=box.scrollHeight-box.scrollTop-box.clientHeight<50,oldTop=box.scrollTop;box.replaceChildren();for(const m of data.messages){const bubble=el("div",m.text||"["+ (m.msg_type||"非文本消息")+"]","inbox-message"+(m.direction==="out"?" out":""));bubble.append(el("div",(m.summary_only?"会话摘要 · 方向未确认":m.direction==="out"?"我":m.direction==="in"?"对方":"方向未确认")+" · "+inboxStamp(m.create_time),"inbox-meta"));for(const p of m.phones||[])bubble.append(el("div","手机号 "+p.number+" · 号段归属地："+(p.region||"未知"),"inbox-meta"));box.append(bubble);}if(!data.messages.length)box.append(el("p","暂无消息记录","muted"));box.scrollTop=nearBottom?box.scrollHeight:oldTop;}const real=Number.isInteger(data.real_count)?data.real_count:data.messages.filter(m=>!m.summary_only).length;const initial=!inboxCanReply;inboxCanReply=data.can_reply===true;inboxActions();if(inboxAccounts.some(a=>a.id===account&&a.platform==="shipinhao")){if(initial||data.read_only)$("inbox-thread-status").textContent=(inboxCanReply?"视频号试验性收发":"视频号接收方待确认，仅可查看")+" · "+real+" 条真实消息"+(real<10?"（不足10条）":"");}return real;}catch(e){if(seq===inboxGeneration)$("inbox-thread-status").textContent="读取失败，保留已有消息："+e.message;}}
async function inboxHistory(){if(inboxBusy||!inboxConv||inboxArchived)return;const account=inboxAccount(),conv=inboxConv;inboxBusy=true;inboxActions();$("inbox-thread-status").textContent="正在拉取历史…";try{const r=await postJSON("/api/inbox/history",{account_id:account,conv_id:conv});if(account===inboxAccount()&&conv===inboxConv){const n=await inboxMessages();$("inbox-thread-status").textContent=r.busy?"后台正在采集，已显示本地记录":r.skipped?"平台采集间隔保护，已显示本地记录":(n===undefined?"历史读取失败":"已显示最近 "+n+" 条真实消息"+(n<10?"（平台或本地记录不足10条）":""));}}catch(e){if(account===inboxAccount()&&conv===inboxConv)$("inbox-thread-status").textContent="历史同步失败，保留本地消息："+e.message;}finally{inboxBusy=false;inboxActions();}}
async function inboxOpen(c){if(inboxBusy)return;inboxContactPhones();inboxReplyGeneration++;inboxMessageFingerprint=null;$("inbox-reply-status").hidden=true;$("inbox-reply-status").dataset.state="";$("inbox-reply-status").textContent="";inboxRememberDraft();inboxSelectedAccount=c.account_id;inboxConv=c.conv_id;inboxArchived=!!c.archived;inboxCanReply=false;$("inbox-peer").textContent=(c.peer_nickname||"未知联系人")+" · "+c.account_name;$("inbox-thread").replaceChildren();$("inbox-thread-status").textContent="正在读取本地记录…";$("inbox-text").value=inboxDrafts.get(inboxContext())||"";inboxActions();for(const [i,b] of [...$("inbox-conversations").querySelectorAll("button")].entries())b.setAttribute("aria-pressed",String(inboxConvs[i]&&inboxSame(inboxConvs[i])));const account=inboxAccount(),n=await inboxMessages();if(inboxConv!==c.conv_id||inboxAccount()!==account)return;if(inboxArchived)return;inboxReplyStatus();if(inboxAccounts.some(a=>a.id===account&&a.platform==="shipinhao"))return;if(inboxAccounts.some(a=>a.id===inboxAccount()&&a.status==="active"))await inboxHistory();else $("inbox-thread-status").textContent="账号需登录，显示本地记录 "+(n??0)+" 条";}
async function inboxSync(){if(inboxBusy||!inboxScope())return;const scope=inboxScope(),account=scope==="all"?"all":Number(scope),experimental=inboxAccounts.some(a=>a.id===account&&a.experimental===true);if(experimental&&!confirm("视频号只读同步尚属试验性，将读取已登录账号的近期私信，不发送消息。继续？"))return;inboxBusy=true;inboxActions();$("inbox-status").textContent="同步中…";try{let r=await postJSON("/api/inbox/sync",{account_id:account,experimental});if(scope===inboxScope()&&r.state==="deferred"&&Number.isFinite(r.force_retry_at)&&confirm("上次采集失败："+(inboxPollStates[r.previous_state]||r.previous_state)+inboxDiagnostic(r)+"\n仍在本地采集间隔内，是否立即重试？平台风控限制仍然有效。")){$("inbox-status").textContent="正在重试…";r=await postJSON("/api/inbox/sync",{account_id:account,experimental,force_retry_at:r.force_retry_at});}if(scope===inboxScope()){await inboxList();if(inboxConv)await inboxMessages();$("inbox-status").textContent=r.state==="queued"?"已启动全部账号同步，完成后自动刷新":r.state==="collected"?(experimental?"试验性采集返回 ":"同步完成：")+r.fetched+" 个会话"+(Number.isInteger(r.messages)?" / "+r.messages+" 条消息":"")+(r.partial?"（采集范围有限）":"")+(r.under_ten?" · "+r.under_ten+" 个会话本轮不足10条":""):r.state==="empty"?"平台未返回会话":r.state==="deferred"?(r.cooldown_scope==="local"?"本地采集间隔 · "+(r.previous_state?"上次："+(inboxPollStates[r.previous_state]||r.previous_state)+inboxDiagnostic(r)+" · ":"")+"可手动重试 "+inboxStamp(r.next_due):"平台风控暂缓，保留本地会话"+(r.next_due?" · 下次 "+inboxStamp(r.next_due):"")):r.state==="busy"?"后台正在采集，稍后自动刷新":"同步未完成："+(inboxPollStates[r.state]||r.state)+inboxDiagnostic(r);}}catch(e){if(scope===inboxScope())$("inbox-status").textContent="同步失败："+e.message;}finally{inboxBusy=false;inboxActions();}}
const inboxReplyLabels={draft:"待审核",pending:"等待发送",doing:"发送中",done:"平台任务已完成",failed:"发送失败",uncertain:"发送结果未确认",canceled:"已取消",unknown:"状态未知"};
async function inboxReplyStatus(){const account=inboxAccount(),conv=inboxConv,seq=++inboxReplyGeneration;if(!account||!conv||inboxArchived)return;const box=$("inbox-reply-status");try{const rows=await request("/api/inbox/reply-status?"+new URLSearchParams({account,conv}));if(seq!==inboxReplyGeneration||account!==inboxAccount()||conv!==inboxConv)return;const latest=rows[0];box.dataset.state=latest?.status||"";box.hidden=!latest;box.textContent=latest?"最近回复："+(inboxReplyLabels[latest.status]||"状态未知")+(latest.status==="uncertain"?"，请先核对平台会话，勿重复发送":""):"";}catch(e){if(seq===inboxReplyGeneration&&account===inboxAccount()&&conv===inboxConv){box.hidden=false;box.textContent="回复状态暂不可用";}}}
async function inboxCachedRefresh({thread=true,reply=true}={}){if(inboxBusy||inboxReading||!inboxScope())return;inboxReading=true;try{await inboxList();if(inboxConv){const tasks=[];if(thread)tasks.push(inboxMessages());if(reply)tasks.push(inboxReplyStatus());await Promise.all(tasks);}}finally{inboxReading=false;}}
$("inbox-account").onchange=()=>{inboxInvalidateList();inboxResetThread();inboxNativeSubscriptions(inboxAccounts);inboxList().then(inboxStatusRefresh);};$("inbox-unread-only").onchange=()=>{if($("inbox-unread-only").checked)$("inbox-archive-only").checked=false;inboxInvalidateList();inboxList();};$("inbox-archive-only").onchange=()=>{if($("inbox-archive-only").checked)$("inbox-unread-only").checked=false;inboxInvalidateList();inboxResetThread();inboxList();};$("inbox-leads-only").onchange=()=>{inboxInvalidateList();inboxResetThread();inboxList();};$("inbox-search").oninput=()=>{inboxInvalidateList();clearTimeout(inboxSearchTimer);inboxSearchTimer=setTimeout(inboxList,250);};$("inbox-mark-read").onclick=async()=>{if(inboxBusy||!inboxConv||inboxArchived)return;const account=inboxAccount(),conv=inboxConv;inboxBusy=true;inboxActions();try{await postJSON("/api/inbox/mark-read",{account_id:account,conv_id:conv});if(account===inboxAccount()&&conv===inboxConv)$("inbox-thread-status").textContent="已标记本地已读";await inboxList();}catch(e){$("inbox-thread-status").textContent="标记已读失败："+e.message;}finally{inboxBusy=false;inboxActions();inboxUnreadRefresh();}};$("inbox-reload").onclick=inboxLoad;$("inbox-sync-now").onclick=inboxSync;$("inbox-history").onclick=inboxHistory;$("inbox-limit").onchange=inboxMessages;$("inbox-text").oninput=()=>{inboxRememberDraft();inboxActions();};
$("inbox-compose").onsubmit=async e=>{e.preventDefault();if(inboxBusy||!inboxConv||inboxArchived)return;const account=inboxAccount(),conv=inboxConv,context=inboxContext(),text=$("inbox-text").value.trim();if(!text)return;if($("inbox-reply-status").textContent.includes("发送结果未确认")&&!confirm("最近一条回复发送结果未确认，请先核对平台会话。确定仍要提交？"))return;let receipt=inboxKeys.get(context);if(!receipt||receipt.text!==text){receipt={text,key:crypto.randomUUID().replaceAll("-","")};inboxKeys.set(context,receipt);}inboxBusy=true;inboxActions();$("inbox-thread-status").textContent="正在发送…";try{const r=await postJSON("/api/inbox/reply",{account_id:account,conv_id:conv,text,key:receipt.key});if(r.id){inboxKeys.delete(context);if(!["failed","canceled","uncertain"].includes(r.status))inboxDrafts.delete(context);}if(account===inboxAccount()&&conv===inboxConv){if(r.id&&!["failed","canceled","uncertain"].includes(r.status))$("inbox-text").value="";$("inbox-thread-status").textContent=r.sent?"已发送":r.status==="pending"||r.status==="doing"?"已提交发送任务，进度见最近回复状态":"发送任务状态："+r.status+"（任务 "+r.id+"），请查看任务队列";await Promise.all([inboxMessages(),inboxReplyStatus()]);if(r.sent&&!inboxAccounts.some(a=>a.id===account&&a.platform==="shipinhao")){try{await postJSON("/api/inbox/history",{account_id:account,conv_id:conv});}catch(_){/* send receipt is independent of a later read */}if(account===inboxAccount()&&conv===inboxConv)await inboxMessages();}}}catch(e){if(account===inboxAccount()&&conv===inboxConv)$("inbox-thread-status").textContent="发送结果未确认，保留草稿；同一内容再次提交使用原编号："+e.message;}finally{inboxBusy=false;inboxActions();}};
// Native XHS SSE is the primary trigger. Keep a low-frequency local fallback
// for reconnects, unsupported accounts, and platform reads without events.
setInterval(()=>{if(!document.hidden&&visibleView("view-inbox-view")&&!inboxBusy&&inboxConv&&["pending","doing"].includes($("inbox-reply-status").dataset.state))inboxReplyStatus();},3000);
setInterval(()=>{if(visibleView("view-inbox-view")){inboxCachedRefresh({reply:!["pending","doing"].includes($("inbox-reply-status").dataset.state)});inboxStatusRefresh();}if(!document.hidden||inboxDesktopEnabled||inboxNativeStreams.size)inboxUnreadRefresh();},15000);
window.addEventListener("pagehide",inboxCloseNativeStreams);
window.addEventListener("pageshow",()=>{if(networkConfigurable)inboxUnreadRefresh();});

