
"use strict";
// getRandomValues is available on trusted-LAN HTTP as well as HTTPS.
function newSubmissionKey(){return Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,"0")).join("");}
const $=id=>document.getElementById(id);
const appearanceKey="creatorhub-appearance",navPreferenceKey="mediahub-native-navigation";
const systemDark=matchMedia("(prefers-color-scheme: dark)");
let currentTheme="system",nativeFull=false;
function readAppearance(){try{const v=JSON.parse(localStorage.getItem(appearanceKey));return v&&typeof v==="object"&&!Array.isArray(v)?v:{};}catch(_){return {};}}
function normalizeTheme(mode){return ["system","light","dark"].includes(mode)?mode:"system";}
function applyTheme(mode){currentTheme=normalizeTheme(mode);document.documentElement.dataset.theme=currentTheme==="system"?(systemDark.matches?"dark":"light"):currentTheme;$("theme-choice").value=currentTheme;}
function applyNativePresentation(){try{const frame=$("native-frame"),w=frame.contentWindow,d=frame.contentDocument;if(!d||!w||w.location.origin!==location.origin||!w.location.pathname.startsWith("/creatorhub/"))return;d.documentElement.dataset.mediahubEmbedded="true";d.documentElement.dataset.mediahubNav=nativeFull?"full":"focused";const api=w.CreatorHubAppearance;if(api?.get&&api?.set&&api.get().theme!==currentTheme)api.set({theme:currentTheme});}catch(_){}}
function updateTheme(mode){mode=normalizeTheme(mode);try{localStorage.setItem(appearanceKey,JSON.stringify({...readAppearance(),theme:mode}));}catch(_){}applyTheme(mode);applyNativePresentation();}
applyTheme(readAppearance().theme);
try{nativeFull=localStorage.getItem(navPreferenceKey)==="full";}catch(_){}
function syncNavButton(){const b=$("native-nav-mode");b.textContent=nativeFull?"常用功能":"全部功能";b.setAttribute("aria-pressed",String(nativeFull));applyNativePresentation();}
$("theme-choice").onchange=()=>updateTheme($("theme-choice").value);
$("native-nav-mode").onclick=()=>{nativeFull=!nativeFull;try{localStorage.setItem(navPreferenceKey,nativeFull?"full":"focused");}catch(_){}syncNavButton();};
function onSystemTheme(){if(currentTheme==="system")applyTheme("system");}
if(systemDark.addEventListener)systemDark.addEventListener("change",onSystemTheme);else systemDark.addListener(onSystemTheme);
window.addEventListener("storage",e=>{if(e.key===appearanceKey||e.key===null){applyTheme(readAppearance().theme);applyNativePresentation();}if(e.key===navPreferenceKey||e.key===null){try{nativeFull=localStorage.getItem(navPreferenceKey)==="full";}catch(_){}syncNavButton();}});

const names={plays:"播放",impressions:"曝光",reads:"阅读",likes:"点赞",comments:"评论",shares:"分享",favorites:"收藏"};
const platforms={douyin:"抖音",shipinhao:"视频号",xhs:"小红书",kuaishou:"快手",tiktok:"TikTok"};
let catalogAccounts=[],catalogOffset=0,worksGeneration=0,accountsGeneration=0;
function allPlatformOptions(includeAll=true){return [...(includeAll?[new Option("全平台","")]:[]),...Object.entries(platforms).map(([value,label])=>new Option(label,value))];}
const statuses={observed:"已观测",decreased:"累计回落",missing:"数据缺失",source_changed:"来源变化",no_new_observation:"无新观测"};
const fmt=x=>x===null||x===undefined?"—":Number(x).toLocaleString("zh-CN");
let current=null, currentQuery="", page=0, aiBusy=false, aiText="", aiRecordId="", aiEnabled=false, manualBusy=false;
const reportWorksPageSizeKey="mediahub.report.worksPageSize",reportWorksPageSizes=[25,50,100,200];
function normalizeReportWorksPageSize(value){const parsed=Number(value);return reportWorksPageSizes.includes(parsed)?parsed:50;}
function getReportWorksPageSize(){try{return normalizeReportWorksPageSize(localStorage.getItem(reportWorksPageSizeKey));}catch(_){return 50;}}
let pageSize=getReportWorksPageSize();

const periodLabels={total:"总计","this-week":"本周","last-week":"上周","this-month":"本月","last-month":"上月",custom:"自定义"};
function periodWindow(period,now=Date.now()){
 const local=new Date(now+8*3600000),y=local.getUTCFullYear(),m=local.getUTCMonth(),d=local.getUTCDate();
 const today=Date.UTC(y,m,d),monday=today-((local.getUTCDay()+6)%7)*86400000,month=Date.UTC(y,m,1);
 let start,end=Math.ceil(local.getTime()/60000)*60000;
 if(period==="total")start=Date.UTC(1970,0,1,8);
 else if(period==="this-week")start=monday;
 else if(period==="last-week"){start=monday-7*86400000;end=monday;}
 else if(period==="this-month")start=month;
 else if(period==="last-month"){start=Date.UTC(y,m-1,1);end=month;}
 else throw Error("无效统计周期");
 if(end<=start)end=start+60000;
 return [start,end].map(t=>new Date(t).toISOString().slice(0,16));
}
function applyPeriodWindow(){if(reportPeriod==="custom")return;const [start,end]=periodWindow(reportPeriod);$("start").value=start;$("end").value=end;}
function setReportPeriod(period){reportPeriod=period;for(const b of document.querySelectorAll("#report-periods [data-period]"))b.setAttribute("aria-pressed",String(b.dataset.period===period));$("report-start-field").hidden=$("report-end-field").hidden=period!=="custom";$("compare").disabled=period==="total";if(period==="total")$("compare").value="";applyPeriodWindow();$("platform-chart-basis").value="end";}
function reportDate(value){return new Date(value+"+08:00").toISOString();}
function query(){return new URLSearchParams({start:reportDate($("start").value),end:reportDate($("end").value),platform:$("platform").value,group:$("report-group").value,accounts:[...$("report-account-options").querySelectorAll("input:checked")].map(x=>x.value).join(","),compare:$("compare").value,weeks:"1",calendar:"1"}).toString();}
function errorContext(d){if(!d)return "";return [d.component&&"模块："+d.component,d.operation&&"操作："+d.operation,d.stage&&"阶段："+d.stage,d.host&&"服务："+d.host,d.model&&"模型："+d.model,d.platform&&"平台："+d.platform,d.account&&"账号："+d.account,d.incident&&"事件编号："+d.incident,d.sqlite_error&&"SQLite："+d.sqlite_error,d.errno!==undefined&&"系统错误码："+d.errno].filter(Boolean).join(" · ");}
async function request(url,options){let res;const read=String(options?.method||"GET").toUpperCase()==="GET";for(let attempt=0;;attempt++){try{res=await fetch(url,options);break;}catch(e){if(!read||attempt>=2||options?.signal?.aborted||!(e instanceof TypeError))throw e;await new Promise(resolve=>setTimeout(resolve,180*(attempt+1)+Math.random()*120));}}if(res.status===401&&!$("lan-logout").hidden){location.replace("/");throw Error("登录已过期");}const data=await res.json();if(!res.ok){const info=errorContext(data.detail);const failure=new Error((data.error||"请求失败")+(info?"；"+info:""));failure.retryMode=data.retry_mode;throw failure;}return data;}
function setChanged(node,key,value){if(node[key]!==value)node[key]=value;}
// Keep native select nodes and an existing selection whenever options are unchanged.
function syncSelectOptions(select,choices){const old=select.value,options=select.options;if(options.length===choices.length&&choices.every(([label,value],i)=>options[i].text===label&&options[i].value===value))return false;select.replaceChildren(...choices.map(([label,value])=>new Option(label,value)));if(typeof old==="string"&&choices.some(([,value])=>value===old))select.value=old;return true;}
function accountChoices(platform="",caption="全部账号"){return [[caption,""],...catalogAccounts.filter(a=>!platform||a.platform===platform).map(a=>[accountOptionLabel(a),String(a.id)])];}
function el(tag,text,cls){const node=document.createElement(tag);node.textContent=text;if(cls)node.className=cls;return node;}
const stateTone={已登录:"success",已观测:"success",成功:"success",完成:"success",正常:"success",已推送:"success",启用:"success",失败:"danger",异常:"danger",需检查:"warning",累计回落:"warning",数据缺失:"warning",数据不足:"warning",部分失败:"warning",来源变化:"warning",暂缓:"warning",结果未知:"warning",结果待确认:"warning",无新观测:"warning",同步中:"active-state",提交中:"active-state",发送中:"active-state",执行中:"active-state",检测中:"active-state",推送中:"active-state",等待:"active-state",停用:"",取消:"",已取消:""};
function tr(parent,values){const row=document.createElement("tr");const empty=typeof values[0]==="string"&&/^(暂无|尚无)/.test(values[0])&&values.slice(1).every(v=>v==="—");if(empty){const cell=el("td",values[0],"empty-state");cell.colSpan=values.length;row.append(cell);}else{const headers=parent.closest("table")?.querySelectorAll("thead th");for(const [i,v] of values.entries()){const cell=el("td",v);if(/^(状态|观测情况)$/.test(headers?.[i]?.textContent||"")&&Object.hasOwn(stateTone,v)){cell.replaceChildren(el("span",v,"state-pill "+stateTone[v]));}row.append(cell);}}parent.append(row);return row;}
function reportTraffic(row,total){ const m=row.metrics||{},xhs=row.platform==="xhs",keys=xhs?["plays","reads","impressions"]:["plays"],active=keys.filter(k=>m[k]?.end!=null||m[k]?.delta!=null); if(!active.length)return ["—","—","数据缺失"]; const title=k=>k==="reads"?"观看/阅读":k==="impressions"?"曝光":names[k],label=(k,v)=>fmt(v)+(xhs?" "+title(k):""); const state=active.map(k=>(xhs?title(k)+"：":"")+(total?(m[k].end==null?"数据缺失":"已观测"):(statuses[m[k].status]||m[k].status||"数据缺失"))); if(xhs&&!active.includes("plays"))state.unshift("播放：未提供"); return [active.map(k=>label(k,m[k].end)).join(" / "),active.map(k=>label(k,m[k].delta)).join(" / "),state.join(" / ")]; }
function renderWorks(){const tbody=$("works"),total=reportPeriod==="total";tbody.replaceChildren();const rows=current?.works||[],pages=Math.max(1,Math.ceil(rows.length/pageSize));page=Math.min(pages-1,Math.max(0,page));for(const h of document.querySelectorAll("[data-work-metric]"))h.textContent=names[h.dataset.workMetric]+(total?"累计":"期末 / 增量");document.querySelector("[data-work-delta]").hidden=total;for(const row of rows.slice(page*pageSize,(page+1)*pageSize)){const m=row.metrics,traffic=reportTraffic(row,total);const line=tr(tbody,[platforms[row.platform]||row.platform,current?.accounts?.find(a=>a.platform===row.platform&&a.account_id===row.account_id)?.account_name||accountName(row.account_id),row.item_id,traffic[0],traffic[1],...["likes","comments","shares","favorites"].map(k=>total?fmt(m[k].end):fmt(m[k].end)+" / "+fmt(m[k].delta)),traffic[2]]);
 const posted=Date.parse(row.published_at);
 line.cells[2].append(el("div",Number.isFinite(posted)?"发布于 "+commentTime(posted/1000):"发布时间未核实","small muted"));
 if(total)line.cells[4].hidden=true;}if(!rows.length){const line=tr(tbody,["暂无数据","—","—","—","—","—","—","—","—","—"]);if(total)line.cells[0].colSpan=9;}$("count").textContent=rows.length+" 条";$("page").textContent=(page+1)+" / "+pages;$("prev").disabled=page===0;$("next").disabled=(page+1)*pageSize>=rows.length;}
function renderWeekly(weekly,calendar){const body=$("weekly-rows");body.replaceChildren();$("weekly-panel").hidden=!calendar;const stamp=t=>new Date(t).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false});if(calendar){const order=["total","this-week","last-week","this-month","last-month"];for(const key of order){const p=calendar[key];$("calendar-"+key+"-range").textContent=key==="total"?"累计":stamp(p.start)+" 至 "+stamp(p.end);}for(const key of Object.keys(calendar.total.totals)){const entries=order.map(period=>calendar[period].totals[key]);tr(body,[names[key],...entries.map((m,i)=>fmt(i===0?m.end:m.delta))]);const row=body.lastElementChild;entries.forEach((m,i)=>{row.children[i+1].title="有效作品 "+(i===0?m.end_covered:m.covered)+" / "+m.total;});}$("weekly-note").textContent="总计为最新有效快照累计；其余四列为对应自然周期增量。缺少可比较快照显示 —，不是零。";}if(!weekly){$("ai-weekly-status").textContent="";return;}const known=Object.values(weekly.current.totals).some(m=>m.end!==null)||Object.values(weekly.previous.totals).some(m=>m.end!==null),growth=[weekly.current,weekly.previous].some(p=>Object.values(p.totals).some(m=>m.covered>0));$("ai-weekly-status").textContent=known?(growth?"报告将自动纳入上周、本周数据及有效增量。":"报告可分析现有累计数据，并说明历史快照不足。"):"暂无有效周统计。";}
function renderFollowers(f){const panel=$("followers-panel");panel.hidden=!f||!f.total_accounts;if(panel.hidden)return;const accounts=$("followers-accounts"),trend=$("followers-trend");accounts.replaceChildren();trend.replaceChildren();$("followers-range").textContent=f.start_date+" 至 "+f.end_date;$("followers-summary").textContent="期末粉丝 "+fmt(f.end)+"（"+f.end_covered+"/"+f.total_accounts+" 个账号） · 净增粉 "+fmt(f.delta)+"（"+f.covered+"/"+f.total_accounts+" 个账号）";for(const a of f.accounts)tr(accounts,[(platforms[a.platform]||a.platform)+" / "+a.account_name,fmt(a.current_account_count),fmt(a.latest),a.latest_date||"—",fmt(a.start),fmt(a.end),fmt(a.delta)]);for(const d of f.trend)tr(trend,[d.date,fmt(d.value),d.covered+" / "+f.total_accounts]);if(!f.trend.length)tr(trend,["暂无趋势","—","—"]);$("followers-note").textContent=f.method+" 账号资料粉丝为最近一次资料缓存，不作为历史期末或净增粉。小红书创作者中心阅读与曝光分别统计，不计入其他平台播放量。";}
function render(r){current=r;page=0;renderWeekly(r.weekly,r.calendar);renderFollowers(r.followers);const cards=$("cards");cards.replaceChildren();for(const [k,v] of Object.entries(r.totals)){const card=el("div","","kpi"),covered=v.end_covered??0;const coverage=el("div",covered+" / "+v.total,"small muted");const track=el("span","","coverage-track"),fill=el("div","","coverage-fill");fill.style.width=(v.total?100*covered/v.total:0)+"%";track.append(fill);coverage.prepend(track);const change=el("div","可比增量 ","period-change");change.append(el("strong",fmt(v.delta)));change.title="有效区间对比 "+v.covered+" / "+v.total+" 个作品";card.append(el("div",names[k]+(reportPeriod==="total"?"累计":"期末累计"),"kpi-label"),el("div",fmt(v.end),"number"));if(reportPeriod!=="total")card.append(change);card.append(coverage);cards.append(card);}renderAccounts();renderWorks();renderComparison(r);renderRanking();renderPlatformChart();const state=$("report-state");state.dataset.state="ready";const workCount=r.work_count??r.works?.length??0;const hasGrowth=Object.values(r.totals).some(v=>v.covered>0);const hasTotals=Object.values(r.totals).some(v=>v.end_covered>0);const scopeLabel=periodLabels[reportPeriod]+" · "+(reportPeriod==="total"?"截至当前累计":$("start").value.replace("T"," ")+" 至 "+$("end").value.replace("T"," ")+"（北京时间）")+" · ";state.textContent=scopeLabel+(r.works?.some(w=>!w.published_at)?"含无发布时间的旧快照 · ":"按实际发布时间筛选 · ")+(!workCount?"当前范围没有已确认发布的作品。":workCount+" 个作品 · "+(r.account_count??r.accounts?.length??0)+" 个账号"+(!hasTotals?" · 暂无有效指标":reportPeriod==="total"?" · 最新有效快照累计":!hasGrowth?" · 区间增量缺少可比较快照":" · 累计与区间增量分别统计"));if(r.scheduled_count)state.textContent+=" · 另有预约待发布 "+r.scheduled_count+" 条（未计入）";if(r.unconfirmed_count)state.textContent+=" · 发布待核实 "+r.unconfirmed_count+" 条（未计入）";const ks=Object.values(r.ks_exclusions||{}),waiting=ks.reduce((n,v)=>n+v.pending,0),unknown=ks.reduce((n,v)=>n+v.unverified,0);if(waiting)state.textContent+=" · 快手创作者平台另有预约 "+waiting+" 条（未计入）";if(unknown)state.textContent+=" · 快手待核实 "+unknown+" 行（未计入）";}
let localSequence=0,localText="",localQuery="",localTimer,localAttempts=0,localVersion="",feedbackVersion=0,localBusy=false,localRequested="";
function displayReport(markdown){
 const article=$("local-output");article.replaceChildren();
 for(const line of markdown.split(/\n+/)){
  if(!line.trim())continue;
  const hit=line.match(/^(#{1,4}) (.+)$/);
  const node=el(hit?"h"+Math.min(hit[1].length+1,5):"p",hit?hit[2]:line);
  article.append(node);
 }
}
async function localReport(save=false,collect=true){
 if($("ai-pane").hidden||!reportScopeReady()||!visibleView("view-report"))return;
 const q=currentQuery,seq=++localSequence,state=$("local-state");
 localBusy=true;
 clearTimeout(localTimer);
 if(localQuery!==q){localAttempts=0;localText="";$("local-output").replaceChildren();}
 localQuery=q;
 $("local-save").disabled=$("local-copy").disabled=true;
 state.textContent=save?"正在保存…":"正在核对本地作品与评论…";
 try{
  const params=new URLSearchParams(q);
  params.set("style",$("local-style").value);
  if(collect&&!save)params.set("collect","1");
  if(save)params.set("save","1");
  const data=await request("/api/local-report?"+params,{method:"POST"});
  if(seq!==localSequence||q!==currentQuery||query()!==q)return;
  localVersion=data.creator_report_version||"";
  feedbackVersion=data.local_feedback_version||0;
  if(collect&&!save)localRequested=q;
  localText=data.markdown;displayReport(localText);
  state.textContent=save?"已保存。可在报告历史中导出 Word、PDF 或 Markdown。":"已根据现有数据自动生成";
  if(save)await historyLoad();
  if(!save&&!$("ai-pane").hidden&&localAttempts<3&&(localAttempts>0||["queued","in_progress"].includes(data.collection?.state))){
   localTimer=setTimeout(()=>{localAttempts++;localReport(false,false)},[20000,45000,90000][localAttempts]);
  }
 }catch(err){if(seq===localSequence)state.textContent=err.message;}
 finally{if(seq===localSequence){localBusy=false;$("local-save").disabled=$("local-copy").disabled=!localText;}}
}
$("local-style").onchange=()=>{
 localSequence++;localText="";localBusy=false;
 $("local-output").replaceChildren();
 $("local-save").disabled=$("local-copy").disabled=true;
 localReport(false,false);
};
$("local-refresh").onclick=()=>{localAttempts=0;localReport();};
$("local-save").onclick=()=>localReport(true,false);
$("local-copy").onclick=async()=>{try{if(localQuery!==query()||!localText)return;await navigator.clipboard.writeText(localText.replace(/^#{1,4} /gm,""));$("local-state").textContent="报告正文已复制";}catch{$("local-state").textContent="请在报告正文中选中内容复制";}};
function reportTab(ai){clearTimeout(localTimer);localSequence++;localBusy=false;localAttempts=0;localRequested="";$("overview-pane").hidden=ai;$("ai-pane").hidden=!ai;$("tab-overview").setAttribute("aria-pressed",String(!ai));$("tab-ai").setAttribute("aria-pressed",String(ai));if(ai){historyLoad();schedulesLoad();}refreshReport();}
$("tab-overview").onclick=()=>reportTab(false);$("tab-ai").onclick=()=>reportTab(true);
function renderPlatformChart(){
 const box=$("platform-chart"),metric=$("platform-chart-metric").value,basis=$("platform-chart-basis").value;
 box.replaceChildren();
 $("platform-chart-note").textContent=(basis==="end"?"按期末有效快照累计。":"按区间内可比较的快照计算增量。红色表示累计数据回落。")+
   "覆盖不足时仅显示已采集作品的小计。"+(metric==="plays"?" 小红书未提供播放量时，绿色条显示观看/阅读量，不计入播放合计。":"");
 const rows=(current?.platforms||[]).map(p=>{
  const fallback=p.platform==="xhs"&&metric==="plays"&&p.metrics.plays?.[basis]==null&&p.metrics.reads?.[basis]!=null;
  const metricData=p.metrics[fallback?"reads":metric];
  return {platform:p.platform,metricData,value:metricData[basis],fallback};
 }).sort((a,b)=>(b.value??-Infinity)-(a.value??-Infinity));
 const max=Math.max(1,...rows.filter(r=>r.value!=null).map(r=>Math.abs(r.value)));
 const coverage=m=>{
  const n=basis==="end"?m.end_covered:m.covered;
  return Number.isInteger(n)&&Number.isInteger(m.total)&&n<m.total?"覆盖 "+n+"/"+m.total+" 条作品":"";
 };
 for(const r of rows){
  const row=el("div","","chart-row"),track=el("div","","chart-track"),fill=el("div","","chart-fill"+(r.value<0?" negative":""));
  fill.style.width=(r.value==null?0:100*Math.abs(r.value)/max)+"%";
  track.append(fill);
  const part=coverage(r.metricData);
  if(r.fallback&&r.value>=0)fill.style.backgroundColor="#138579";
  let label=(part&&r.value!=null?"小计 ":"")+fmt(r.value);
  if(r.fallback)label+=" 观看/阅读";
  row.append(el("div",platforms[r.platform]||r.platform,"chart-label"),track,el("div",label,"chart-value"));
  const note=r.value!=null?part:"";
  if(note)row.append(el("div",note,"chart-coverage muted"));
  box.append(row);
 }
 if(!rows.length)box.append(el("div","暂无有效数据","chart-empty"));
}
$("platform-chart-metric").onchange=renderPlatformChart;$("platform-chart-basis").onchange=()=>{if(!current)return;renderPlatformChart();renderRanking();renderAccounts();renderComparison(current);};
function renderRanking(){
 const metric=$("rank-metric").value,basis=metric==="interaction_rate"?"delta":$("platform-chart-basis").value,box=$("rank-rows"),works=current?.works||[],trafficMetric=["reads","impressions"].includes(metric)?metric:"plays";
 const data=basis==="end"?(()=>{const rows=works.filter(w=>Number.isFinite(w.metrics?.[metric]?.end)).map(w=>({platform:w.platform,account_id:w.account_id,item_id:w.item_id,value:w.metrics[metric].end,plays:w.metrics.plays.end}));rows.sort((a,b)=>b.value-a.value||(a.platform+"|"+a.account_id+"|"+a.item_id).localeCompare(b.platform+"|"+b.account_id+"|"+b.item_id));return {eligible:rows.length,total:works.length,rows:rows.slice(0,20)};})():current?.rankings?.[metric];
 box.replaceChildren();$("rank-plays-heading").textContent=basis==="end"?"期末"+names[trafficMetric]:names[trafficMetric]+"增量";
 $("rank-coverage").textContent=(data?"有效作品 "+data.eligible+" / "+data.total+" · 前20名":"暂无有效数据")+(metric==="interaction_rate"?" · 区间互动率仅统计同来源、同观测时间、播放增量大于0的完整指标。":basis==="end"?" · 按期末累计排序":" · 按有效非负区间增量排序");
 const directory=new Map((current?.accounts||[]).map(a=>[a.platform+"|"+a.account_id,a.account_name||a.account_id]));
 for(const [i,r] of (data?.rows||[]).entries())tr(box,[i+1,platforms[r.platform]||r.platform,directory.get(r.platform+"|"+r.account_id)||r.account_id,r.item_id,metric==="interaction_rate"?r.value.toFixed(2)+"%":fmt(r.value),fmt(trafficMetric==="plays"?r.plays:r.value)]);
 if(!data?.rows?.length)tr(box,["暂无排行","—","—","—","—","—"]);
}
$("rank-metric").onchange=renderRanking;
function groupLabel(group){return group==null?"未知分组":group||"未分组";}
function renderAccounts(){
 const metric=$("account-rank-metric").value,basis=$("platform-chart-basis").value,body=$("accounts"),groups=$("report-group-rows");body.replaceChildren();groups.replaceChildren();if(!current)return;
 const cmp=current.comparison,accountCmp=new Map((cmp?.accounts||[]).map(a=>[a.platform+"|"+a.account_id,a.metrics[metric]])),groupCmp=new Map((cmp?.account_groups||[]).map(g=>[g.group,g.metrics[metric]])),cover=basis==="end"?"end_covered":"covered";
 for(const h of document.querySelectorAll("[data-account-basis]"))h.textContent=basis==="end"?"期末累计":"本期增量";
 for(const h of document.querySelectorAll("[data-period-column]"))h.hidden=!cmp;
 const values=(m,c)=>[fmt(m[basis]),(m[cover]??0)+"/"+m.total,...(cmp?[fmt(c?.current),fmt(c?.previous),c?.percent==null?"—":c.percent.toFixed(2)+"%",c?c.matched+"/"+c.common_works:"—"]:[])];
 const sort=(a,b)=>(b.metrics[metric][basis]??-Infinity)-(a.metrics[metric][basis]??-Infinity);
 for(const a of [...current.accounts].sort(sort))tr(body,[platforms[a.platform]||a.platform,a.account_name||a.account_id,groupLabel(a.group),a.work_count,...values(a.metrics[metric],accountCmp.get(a.platform+"|"+a.account_id))]);
 if(!current.accounts.length)tr(body,["暂无数据",...Array(cmp?9:5).fill("—")]);
 for(const g of [...(current.account_groups||[])].sort(sort))tr(groups,[groupLabel(g.group),g.account_count,g.work_count,...values(g.metrics[metric],groupCmp.get(g.group))]);
 if(!(current.account_groups||[]).length)tr(groups,["暂无数据",...Array(cmp?8:4).fill("—")]);
}
$("account-rank-metric").onchange=renderAccounts;
function renderComparison(r){const p=$("platform-totals"),basis=$("platform-chart-basis").value,cover=basis==="end"?"end_covered":"covered";p.replaceChildren();for(const h of document.querySelectorAll("[data-report-metric]"))h.textContent=names[h.dataset.reportMetric]+(basis==="end"?"累计":"增量");const metrics=["plays","impressions","reads","likes","comments","shares","favorites"];for(const a of r.platforms||[])tr(p,[platforms[a.platform]||a.platform,a.work_count,...metrics.map(k=>fmt(a.metrics[k][basis])+" ("+(a.metrics[k][cover]??0)+"/"+a.metrics[k].total+")")]);if(!(r.platforms||[]).length)tr(p,["暂无数据","—","—","—","—","—","—","—","—"]);const comp=r.comparison;$("comparison-panel").hidden=!comp;const body=$("comparison-rows");body.replaceChildren();if(!comp)return;$("comparison-method").textContent="基期："+new Date(comp.start).toLocaleString()+" — "+new Date(comp.end).toLocaleString()+"。"+comp.method;for(const scope of [{platform:"",metrics:comp.totals},...comp.platforms])for(const k of metrics){const m=scope.metrics[k];tr(body,[platforms[scope.platform]||"全平台",names[k],fmt(m.current),fmt(m.previous),fmt(m.difference),m.percent===null?"—":m.percent.toFixed(2)+"%",m.matched+"/"+m.common_works]);}}
let reportRequest=0,reportLoading=false,reportNeedsRefresh=false,lastReportSync="",reportPeriod="total",lastRequestedQuery="",nextReportRetry=0;
function reportScopeReady(){try{return !reportLoading&&!!currentQuery&&query()===currentQuery;}catch(_){return false;}}
function updateReportActions(){const ready=reportScopeReady();setChanged($("export"),"disabled",!ready);setChanged($("export-xlsx"),"disabled",!ready);setChanged($("ai"),"disabled",!ready||!aiEnabled||aiBusy||manualBusy);setChanged($("ai-manual-copy"),"disabled",!ready||aiBusy||manualBusy);setChanged($("ai-manual-import"),"disabled",aiBusy||manualBusy||!$("ai-manual-response").value.trim());setChanged($("ai-manual-preview"),"disabled",$("ai-manual-import").disabled);setChanged($("ai-manual-response"),"readOnly",manualBusy);setChanged($("ai-manual-copy-again"),"disabled",manualBusy);setChanged($("ai-manual-close"),"disabled",manualBusy);}
async function load(){const serial=++reportRequest;const submit=$("filters").querySelector("button[type=submit]"),state=$("report-state");reportLoading=true;submit.disabled=true;updateReportActions();state.dataset.state="loading";state.textContent=current?"正在刷新数据，保留上次结果…":"正在加载数据…";try{$("error").textContent="";const q=query();lastRequestedQuery=q;const r=await request("/api/report?"+q);if(serial!==reportRequest)return;render(r);currentQuery=q;nextReportRetry=0;}catch(e){if(serial===reportRequest){nextReportRetry=Date.now()+30000;state.dataset.state="error";state.textContent=(current?"刷新失败，已保留上次结果：":"数据加载失败：")+e.message;}}finally{if(serial===reportRequest){reportLoading=false;submit.disabled=false;updateReportActions();if(!nextReportRetry&&!$("ai-pane").hidden)localReport(false,localRequested!==currentQuery);if(reportNeedsRefresh){reportNeedsRefresh=false;refreshReport();}}}}
function refreshReport(){if(!visibleView("view-report")||aiBusy)return;if(reportLoading){reportNeedsRefresh=true;return;}try{if(lastRequestedQuery&&query()!==lastRequestedQuery)return;}catch(_){return;}applyPeriodWindow();load();}
let upstreamReady=false,nativeAvailable=false,nativeMode=false,nativeLoaded=false,nativeScroll=0;
$("native-frame").addEventListener("load",()=>{if(!nativeLoaded)return;try{const d=$("native-frame").contentDocument;if(d&&d.contentType!=="text/html"){nativeLoaded=false;return;}}catch(_){}syncNavButton();});
function switchWorkspace(open){if(open&&(!nativeAvailable||!upstreamReady))return;const button=$("upstream");if(open){nativeScroll=window.scrollY;if(!nativeLoaded){$("native-frame").src="/creatorhub/";nativeLoaded=true;}$("mediahub-workspace").hidden=true;$("native-workspace").hidden=false;document.body.classList.add("native-mode");}else{$("native-workspace").hidden=true;$("mediahub-workspace").hidden=false;document.body.classList.remove("native-mode");window.scrollTo(0,nativeScroll);}nativeMode=open;if(open){inboxCloseNativeStreams();cancelLogRead();}else{pollVisible();inboxUnreadRefresh();}$("native-nav-mode").hidden=!open;if(open)syncNavButton();$("workspace-mediahub").setAttribute("aria-pressed",String(!open));button.setAttribute("aria-pressed",String(open));button.disabled=!nativeAvailable||!upstreamReady;$("location-title").textContent=open?"CreatorHub":document.querySelector(".nav-button.active")?.textContent.trim()||"数据总览";}
$("upstream").onclick=()=>{if(!nativeMode)switchWorkspace(true);};$("workspace-mediahub").onclick=()=>{if(nativeMode)switchWorkspace(false);};
async function status(){if(activePolls.has("status"))return;activePolls.add("status");try{const s=await request("/api/status");const u=s.upstream_state;const wasReady=upstreamReady;upstreamReady=!!u?.ready;if(upstreamReady!==wasReady)inboxUpstreamChanged();updateAccountSyncState();setChanged($("upstream-alert"),"hidden",upstreamReady);setChanged($("upstream-message"),"textContent",u?u.message+(u.exit_code!==null?" · 退出码 "+u.exit_code:"")+(u.phase==="failed"?" · 详细启动日志：data/logs/launcher.log":""):"正在检测 CreatorHub 后台");setChanged($("upstream-retry"),"hidden",!u?.can_retry);setChanged($("account-add"),"disabled",!upstreamReady);setChanged($("login-start"),"disabled",!upstreamReady||loginBusy);setChanged($("lan-logout"),"hidden",!s.session_login);networkConfigurable=s.network_configurable===true;setChanged($("settings-tab-network"),"hidden",!networkConfigurable);nativeAvailable=s.native_available!==false;setChanged($("upstream"),"title",nativeAvailable?"打开 CreatorHub":"局域网未开启 CreatorHub 访问");setChanged($("upstream"),"disabled",!nativeAvailable||!upstreamReady);if(nativeMode&&!nativeAvailable)switchWorkspace(false);if(upstreamReady&&nativeAvailable&&new URLSearchParams(location.search).get("view")==="creatorhub"){history.replaceState(null,"","/");switchWorkspace(true);}aiEnabled=s.ai_enabled;setChanged($("vault-status"),"textContent",s.secure_storage?"":"系统凭据库不可用：密钥和 Webhook 重启后需重新输入。");updateReportActions();setChanged($("ai-info"),"textContent",aiEnabled?"点击生成将向已配置模型发送匿名汇总指标；不会发送账号凭据、私信或作品标题。":"未配置模型，可复制分析参数交给外部 AI，再导入报告。");setChanged($("header-status").dataset,"state",s.status==="error"?"error":upstreamReady&&s.status==="ok"?"ok":"waiting");const time=s.time?new Date(s.time).toLocaleString():"";setChanged($("status"),"textContent",s.status==="ok"?"最近同步 "+time+" · "+s.processed+" 条":s.status==="error"?"同步失败 · "+(s.message||"未知错误"):s.status==="waiting"?"等待账号作品同步":"正在同步");if(s.status==="ok"&&s.time&&s.time!==lastReportSync){lastReportSync=s.time;refreshReport();}else if(nextReportRetry&&Date.now()>=nextReportRetry&&!reportLoading){nextReportRetry=Date.now()+30000;refreshReport();}
else if(((s.creator_report_version&&s.creator_report_version!==localVersion)||
         (s.local_feedback_version&&s.local_feedback_version!==feedbackVersion))&&!localBusy&&
        !document.hidden&&visibleView("view-report")&&!$("ai-pane").hidden&&
        localQuery===currentQuery&&reportScopeReady()){
 // A late commit only refreshes the visible draft, never collection or saved history.
 localReport(false,false);
}}catch(e){if(upstreamReady){upstreamReady=false;inboxUpstreamChanged();}setChanged($("header-status").dataset,"state","error");setChanged($("status"),"textContent","服务连接失败");}finally{activePolls.delete("status");}}
$("filters").addEventListener("submit",e=>{e.preventDefault();$("report-account-picker").open=false;load();});for(const b of document.querySelectorAll("#report-periods [data-period]"))b.onclick=()=>{setReportPeriod(b.dataset.period);if(reportPeriod!=="custom")load();else updateReportActions();};$("export").onclick=()=>{if(reportScopeReady())location.href="/api/export?"+currentQuery;};$("export-xlsx").onclick=()=>{if(reportScopeReady())location.href="/api/export/xlsx?"+currentQuery;};const reportPageSizeControl=$("report-works-page-size");
reportPageSizeControl.value=String(pageSize);
reportPageSizeControl.onchange=()=>{pageSize=normalizeReportWorksPageSize(reportPageSizeControl.value);reportPageSizeControl.value=String(pageSize);try{localStorage.setItem(reportWorksPageSizeKey,String(pageSize));}catch(_){} page=0;renderWorks();};
$("prev").onclick=()=>{page--;renderWorks();};$("next").onclick=()=>{page++;renderWorks();};

$("sync").onclick=async()=>{$("sync").disabled=true;try{const r=await request("/api/sync",{method:"POST"});if(r.status==="error")$("error").textContent="同步失败 · "+(r.message||"未知错误");await status();if(r.status==="ok")await load();}catch(e){$("error").textContent=e.message;}finally{$("sync").disabled=false;}};
$("ai").onclick=()=>generateReport(false);
async function generateReport(nonStreaming){
if(!reportScopeReady()||!aiEnabled||aiBusy||manualBusy)return;
const reportQuery=currentQuery;
aiBusy=true;updateReportActions();$("ai").disabled=true;$("download-ai").disabled=true;aiText="";aiRecordId="";$("ai-output").textContent="";const key=newSubmissionKey(),started=Date.now(),progress=$("ai-progress");progress.hidden=false;progress.textContent="准备报告数据…";let active=true,polling=false;const stages={idle:"准备报告数据",preparing:"读取报告数据",waiting:"等待模型首包",receiving:"模型已响应",reasoning:"模型正在推理",writing:"接收报告正文",saving:"保存报告",done:"报告已保存",failed:"生成失败"};async function poll(){if(!active||polling)return;polling=true;try{const p=await request("/api/ai-progress?"+new URLSearchParams({key}));if(!active)return;progress.textContent=(stages[p.stage]||"生成中")+" · 已用时 "+Math.floor((Date.now()-started)/1000)+" 秒"+(p.characters?" · 已接收 "+p.characters+" 字符":"");}catch(_){if(active)progress.textContent="生成请求仍在等待 · 已用时 "+Math.floor((Date.now()-started)/1000)+" 秒";}finally{polling=false;}}const timer=setInterval(poll,2000);try{const q=new URLSearchParams(currentQuery);q.set("progress_key",key);if(nonStreaming)q.set("response_mode","json");const r=await request("/api/ai-report?"+q,{method:"POST"});aiRecordId=r.id;aiText="# AI 运营报告\n\n模型："+r.model+"\n区间（UTC）："+r.start+" — "+r.end+"\n\n"+r.markdown;$("ai-output").textContent=aiText;$("download-ai").disabled=false;active=false;progress.textContent="报告已保存 · 耗时 "+Math.floor((Date.now()-started)/1000)+" 秒";await historyLoad();}catch(e){
    active=false;
    progress.textContent="生成未完成";
    $("ai-output").textContent=e.message;
    if(!nonStreaming && e.retryMode==="json"){
        const retry=document.createElement("button");
        retry.type="button";
        retry.textContent="改用非流式重新生成";
        retry.onclick=()=>{
            if(currentQuery!==reportQuery || !reportScopeReady()){
                progress.textContent="统计范围已变化，请按当前范围重新生成。";
                return;
            }
            generateReport(true);
        };
        progress.append(" ",retry);
    }
}finally{active=false;clearInterval(timer);aiBusy=false;updateReportActions();}
}
async function copyManualPrompt(){const field=$("ai-manual-prompt");try{if(!navigator.clipboard)throw Error("clipboard");await navigator.clipboard.writeText(field.value);$("ai-manual-status").textContent="已复制，发送给 AI 后将返回内容粘贴到下方。";}catch(_){field.focus();field.select();try{if(document.execCommand("copy")){$("ai-manual-status").textContent="已复制，发送给 AI 后将返回内容粘贴到下方。";return;}}catch(_){}$("ai-manual-status").textContent="浏览器未授权剪贴板，已选中参数，请手动复制。";}}
$("ai-manual-copy").onclick=async()=>{if(!reportScopeReady()||aiBusy||manualBusy)return;manualBusy=true;updateReportActions();$("ai-manual-panel").hidden=false;$("ai-manual-prompt-box").hidden=true;$("ai-manual-status").textContent="准备分析参数…";try{const r=await request("/api/ai-manual/prepare?"+currentQuery,{method:"POST"});$("ai-manual-prompt").value=r.prompt;$("ai-manual-prompt-box").hidden=false;await copyManualPrompt();}catch(e){$("ai-manual-status").textContent=e.message;}finally{manualBusy=false;updateReportActions();}};
$("ai-manual-copy-again").onclick=copyManualPrompt;
$("ai-manual-open").onclick=()=>{$("ai-manual-panel").hidden=false;$("ai-manual-response").focus();};
$("ai-manual-close").onclick=()=>{$("ai-manual-panel").hidden=true;};
$("ai-manual-response").oninput=()=>{$("ai-manual-preview-box").hidden=true;$("ai-manual-preview-text").textContent="";$("ai-manual-status").textContent="";updateReportActions();};
$("ai-manual-preview").onclick=async()=>{if(aiBusy||manualBusy||!$("ai-manual-response").value.trim())return;manualBusy=true;updateReportActions();$("ai-manual-preview-box").hidden=true;$("ai-manual-status").textContent="正在校验…";try{const r=await postJSON("/api/ai-manual/preview",{response:$("ai-manual-response").value});$("ai-manual-preview-scope").textContent="原统计区间（UTC）："+r.start+" — "+r.end+" · "+(platforms[r.platform]||"全平台")+(r.imported?" · 已导入":" · 尚未保存");$("ai-manual-preview-text").textContent=r.markdown;$("ai-manual-preview-box").hidden=false;$("ai-manual-status").textContent="格式与任务编号校验通过，请核对报告内容。";}catch(e){$("ai-manual-status").textContent=e.message;}finally{manualBusy=false;updateReportActions();}};
$("ai-manual-import").onclick=async()=>{if(aiBusy||manualBusy||!$("ai-manual-response").value.trim())return;manualBusy=true;updateReportActions();$("ai-manual-status").textContent="正在验证并保存…";try{const r=await postJSON("/api/ai-manual/import",{response:$("ai-manual-response").value});aiRecordId=r.id;aiText="# AI 运营报告\n\n模型："+r.model+"\n区间（UTC）："+r.start+" — "+r.end+"\n\n"+r.markdown;$("ai-output").textContent=aiText;$("ai-progress").hidden=true;$("download-ai").disabled=false;$("ai-manual-response").value="";$("ai-manual-preview-box").hidden=true;$("ai-manual-preview-text").textContent="";$("ai-manual-status").textContent="已导入原统计区间的报告。";await historyLoad();}catch(e){$("ai-manual-status").textContent=e.message;}finally{manualBusy=false;updateReportActions();}};
$("download-ai").onclick=()=>{if(aiRecordId)location.href="/api/history/"+encodeURIComponent(aiRecordId)+"/export";};
function readModel(){if(!modelReadPending)modelReadPending=request("/api/model").finally(()=>{modelReadPending=null;});return modelReadPending;}
async function sharedAIStatus(){if(modelSaving||activePolls.has("sharedAIStatus"))return;activePolls.add("sharedAIStatus");try{const m=await readModel();$("shared-ai-status").textContent=m.shared_ai?.message||"共享模型状态未知";}catch(e){$("shared-ai-status").textContent=e.message;}finally{activePolls.delete("sharedAIStatus");}}
async function modelLoad(){if(modelLoading)return;modelLoading=true;const form=$("model-form");for(const input of form.elements)input.disabled=true;try{const m=await readModel();$("shared-ai-status").textContent=m.shared_ai?.message||"共享模型状态未知";$("model-url").value=m.base_url;$("model-name").value=m.model;$("model-effort").value=m.reasoning_effort||"";$("report-style").value=m.report_style||"standard";$("custom-prompt").value=m.custom_prompt||"";if(m.custom_prompt)$("model-advanced").open=true;$("model-key").placeholder=m.has_key?"已设置，留空保留":"输入 API Key（可选）";modelLoaded=true;}catch(e){$("model-message").textContent="配置读取失败："+e.message;}finally{modelLoading=false;for(const input of form.elements)input.disabled=!modelLoaded;$("model-save").disabled=!modelLoaded||modelSaving;$("model-key").disabled=$("clear-key").checked||!modelLoaded;}}
$("clear-key").onchange=()=>{$("model-key").disabled=$("clear-key").checked;if($("clear-key").checked)$("model-key").value="";};
$("model-form").onsubmit=async e=>{e.preventDefault();if(!modelLoaded||modelLoading||modelSaving)return;modelSaving=true;$("model-save").disabled=true;const payload={base_url:$("model-url").value,model:$("model-name").value,reasoning_effort:$("model-effort").value,report_style:$("report-style").value,custom_prompt:$("custom-prompt").value};if($("clear-key").checked)payload.api_key="";else if($("model-key").value)payload.api_key=$("model-key").value;try{if(modelReadPending){try{await modelReadPending;}catch(_){}}await request("/api/model",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});$("model-key").value="";$("clear-key").checked=false;$("model-message").textContent="配置已保存";await modelLoad();await status();}catch(e){$("model-message").textContent=e.message;}finally{modelSaving=false;$("model-save").disabled=!modelLoaded||modelLoading;}};
function historyPeriod(record){
 const bj=t=>new Date(Date.parse(t)+28800000).toISOString().slice(0,16).replace("T"," ");
 const start=bj(record.start),end=bj(record.end);
 return start.endsWith("00:00")&&end.endsWith("00:00")&&start<end?
  start.slice(0,10)+" 至 "+bj(new Date(Date.parse(record.end)-1).toISOString()).slice(0,10):
  start+" 至 "+end+"（不含）";
}
async function historyLoad(){try{const records=await request("/api/history");const select=$("notify-report");const selected=select.value;select.replaceChildren(new Option("选择历史报告",""));for(const r of records)select.add(new Option(historyPeriod(r)+" · "+r.model+" · "+new Date(r.created_at).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai"}),r.id));select.value=selected;updateNotifyActions();const table=$("history");table.replaceChildren();for(const record of records){const row=document.createElement("tr");for(const value of [new Date(record.created_at).toLocaleString(),record.model,historyPeriod(record),platforms[record.platform]||"全平台"])row.append(el("td",value));const actions=el("td","");const open=el("button","查看");open.onclick=async()=>{try{const r=await request("/api/history/"+record.id);aiRecordId=r.id;$("optional-analysis").open=true;aiText=r.markdown;$("ai-output").textContent=(r.model==="本地自动报告"?"历史快照 · 生成于 "+new Date(r.created_at).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai"})+"（北京时间）。后续同步不会更改原报告，最新统计请查看同周期的实时报告。\n\n":"")+aiText;$("download-ai").disabled=false;$("ai-output").scrollIntoView({block:"center"});}catch(e){$("history-message").textContent=e.message;}};const download=el("a","Markdown","button");download.href="/api/history/"+record.id+"/export";const del=el("button","删除","danger-action");del.onclick=async()=>{if(!confirm("删除这份历史报告？"))return;try{await request("/api/history/"+record.id+"/delete",{method:"POST"});await historyLoad();}catch(e){$("history-message").textContent=e.message;}};const word=el("a","Word","button");word.href="/api/history/"+record.id+"/word";const pdf=el("a","PDF","button");pdf.href="/api/history/"+record.id+"/print";pdf.target="_blank";pdf.rel="noopener noreferrer";const menu=el("details","","export-menu");menu.append(el("summary","导出"));const options=el("div","","export-options");options.append(download,word,pdf);menu.append(options);actions.append(open,menu,del);row.append(actions);table.append(row);}if(!records.length)tr(table,["暂无历史报告","—","—","—","—"]);}catch(e){$("history-message").textContent=e.message;}}
async function postJSON(path,payload){return request(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});}
let targetsPending=null,notifySendBusy=false,notifySaving=false,scopeReady={dm:false,schedule:false};
$("notify-provider").onchange=()=>{$("notify-url").placeholder=$("notify-provider").value==="dingtalk"?"https://oapi.dingtalk.com/robot/send?access_token=…":"https://open.feishu.cn/open-apis/bot/v2/hook/…";};
function readTargets(){if(!targetsPending)targetsPending=request("/api/notifications").finally(()=>{targetsPending=null;});return targetsPending;}
function fillScopeAccounts(kind){let choices=accountChoices($(kind+"-platform").value);if(kind==="dm"){const excluded=new Set(catalogAccounts.filter(a=>a.platform==="kuaishou").map(a=>String(a.id)));choices=choices.filter(([,id])=>!excluded.has(id));}syncSelectOptions($(kind+"-account"),choices);}
async function loadScopeAccounts(kind){try{await refreshCatalogAccounts();fillScopeAccounts(kind);scopeReady[kind]=true;$(kind+"-account").disabled=false;}catch(e){scopeReady[kind]=false;$(kind+"-account").disabled=true;$(kind==="dm"?"notify-message":"schedule-status").textContent="账号列表加载失败："+e.message;}}
$("dm-platform").onchange=()=>{if(scopeReady.dm)fillScopeAccounts("dm");};$("schedule-platform").onchange=()=>{if(scopeReady.schedule)fillScopeAccounts("schedule");};
function updateNotifyActions(){const n=$("targets").querySelectorAll("input:checked").length,total=$("targets").querySelectorAll("input").length;$("notify-selection").textContent="已选 "+n+" / "+total;$("notify-test").disabled=notifySendBusy||!n;$("notify-send").disabled=notifySendBusy||!n||!$("notify-report").value;$("notify-select-all").disabled=!total||n===total;$("notify-select-none").disabled=!n;}
$("targets").addEventListener("change",updateNotifyActions);$("notify-report").addEventListener("change",updateNotifyActions);for(const [id,checked] of [["notify-select-all",true],["notify-select-none",false]])$(id).onclick=()=>{for(const input of $("targets").querySelectorAll("input"))input.checked=checked;updateNotifyActions();};
async function targetsLoad(){try{const data=await readTargets();const box=$("targets"),chosen=new Set([...box.querySelectorAll("input:checked")].map(x=>x.value));box.replaceChildren();for(const target of data){const row=el("div","","target-row");const label=el("label","");label.style.display="flex";label.style.alignItems="center";const input=document.createElement("input");input.type="checkbox";input.value=target.name;input.checked=chosen.has(target.name);label.append(input,el("span",target.name+" · "+(target.provider==="dingtalk"?"钉钉":"飞书")+(target.signed?" · 已签名":"")+(target.dm_enabled?" · 私信 "+(platforms[target.platform]||"全平台")+(target.account?" / "+accountName(target.account):""):"")));const del=el("button","移除","danger-action");del.onclick=async()=>{if(!confirm("移除这个推送目标？关联规则将不再向此目标发送通知。"))return;try{await postJSON("/api/notifications/delete",{name:target.name});await targetsLoad();}catch(e){$("notify-message").textContent=e.message;}};const comments=el("button",target.comment_enabled?"评论通知：开":"评论通知：关");comments.type="button";comments.setAttribute("aria-pressed",String(!!target.comment_enabled));comments.title="沿用该机器人的平台和账号范围；只推送开启后的新评论";comments.onclick=async()=>{comments.disabled=true;try{await postJSON("/api/notifications/comments",{name:target.name,enabled:!target.comment_enabled});await targetsLoad();}catch(e){$("notify-message").textContent=e.message;comments.disabled=false;}};row.append(label,comments);if(["","xhs","douyin"].includes(target.platform||""))for(const [category,title] of [["likes","赞/收藏"],["connections","新增关注"]]){const enabled=(target.interaction_categories||[]).includes(category),btn=el("button",title+"："+(enabled?"开":"关"));btn.type="button";btn.setAttribute("aria-pressed",String(enabled));btn.onclick=async()=>{btn.disabled=true;try{await postJSON("/api/notifications/interactions",{name:target.name,category,enabled:!enabled});await targetsLoad();}catch(e){$("notify-message").textContent=e.message;btn.disabled=false;}};row.append(btn);}row.append(del);box.append(row);}if(!data.length)box.append(el("p","暂无推送目标","muted"));updateNotifyActions();}catch(e){$("notify-message").textContent=e.message;}}
$("notify-form").onsubmit=async e=>{e.preventDefault();if(notifySaving)return;if(!scopeReady.dm&&$("dm-enabled").checked){$("notify-message").textContent="账号列表尚未就绪，请重新进入通知页面";return;}notifySaving=true;const button=e.currentTarget.querySelector("button[type=submit]");button.disabled=true;try{await postJSON("/api/notifications/add",{name:$("notify-name").value,provider:$("notify-provider").value,url:$("notify-url").value,secret:$("notify-secret").value,dm_enabled:$("dm-enabled").checked,platform:$("dm-platform").value,account:$("dm-account").value.trim()});$("notify-url").value="";$("notify-secret").value="";$("notify-name").value="";$("notify-config").open=false;await targetsLoad();$("notify-message").textContent="目标已配置";}catch(e){$("notify-message").textContent=e.message;}finally{notifySaving=false;button.disabled=false;}};
async function pushReport(test){if(notifySendBusy)return;const names=Array.from($("targets").querySelectorAll("input:checked"),x=>x.value);if(!names.length){$("notify-message").textContent="请选择推送目标";return;}const report_id=$("notify-report").value;if(!test&&!report_id){$("notify-message").textContent="请选择历史报告";return;}if(!confirm("向 "+names.length+" 个机器人发送"+(test?"测试消息":"报告摘要")+"？"))return;notifySendBusy=true;updateNotifyActions();try{const results=await postJSON("/api/notifications/"+(test?"test":"report"),{names,report_id});$("notify-message").textContent=results.map(x=>x.name+"："+(x.status==="sent"?"成功":"失败 "+x.reason)).join("；");}catch(e){$("notify-message").textContent=e.message;}finally{notifySendBusy=false;updateNotifyActions();}}
$("notify-test").onclick=()=>pushReport(true);$("notify-send").onclick=()=>pushReport(false);
let dmLogFingerprint=null;
async function dmLog(){
 if(activePolls.has("dmLog"))return;
 activePolls.add("dmLog");$("dm-reload").disabled=true;
 try{
  const data=await request("/api/notifications/log"),labels={pending:"等待",sent:"成功",sending:"发送中",failed:"失败",uncertain:"结果待确认",cancelled:"取消",expired:"已过期（不推送）"};
  const duration=n=>n<0?"时钟待核对":n<60?n+"秒":Math.floor(n/60)+"分"+n%60+"秒";
  const elapsed=ms=>ms<1000?ms+"毫秒":(ms/1000).toFixed(1)+"秒";
  const timing=r=>[Number.isInteger(r.queued_at)?"采集/入队 "+duration(r.queued_at-r.event_time):"",
   Number.isInteger(r.queued_at)&&Number.isInteger(r.send_started_at)?"发送前 "+duration(r.send_started_at-r.queued_at):"",
   Number.isInteger(r.send_elapsed_ms)?"Webhook "+elapsed(r.send_elapsed_ms):"",
   !Number.isInteger(r.send_started_at)&&Number.isInteger(r.queued_at)&&Number.isInteger(r.sent_at)?"投递合计 "+duration(r.sent_at-r.queued_at):"",
   Number.isInteger(r.sent_at)?"总耗时 "+duration(r.sent_at-r.event_time):"",r.reason||""].filter(Boolean).join(" · ")||"—";
  const rows=data.map(r=>[r.target,(platforms[r.platform]||r.platform)+" · "+accountName(r.account),new Date(r.event_time*1000).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false}),(labels[r.status]||r.status)+" · "+r.attempts+" 次",timing(r)]);
  const fingerprint=JSON.stringify(rows);
  if(fingerprint!==dmLogFingerprint){
   const box=$("dm-log");box.replaceChildren();
   for(const row of rows)tr(box,row);
   if(!rows.length)tr(box,["暂无记录","—","—","—","—"]);
   dmLogFingerprint=fingerprint;
  }
  $("dm-history-count").textContent=data.length+" 条";$("dm-log-status").textContent="";
  try{
   const h=await request("/api/notifications/health"),scanner=h.scanner||{};
   const scanLabel=!h.scanner_alive?"扫描线程未运行":scanner.error?"扫描异常":!h.source_available?"等待上游数据库":!scanner.last_ok?"等待首次扫描":Date.now()/1000-scanner.last_ok>60?"扫描超过60秒未完成":"扫描正常";
   $("dm-health").textContent=[h.scheduler_alive?"接收调度运行中":"接收调度未运行",scanLabel,h.sender_alive?"发送线程运行中":"发送线程未运行","待发送 "+h.pending+" 条（可发送 "+h.ready+" / 等待重试 "+h.retry_waiting+"）","发送中 "+h.sending+" 条",Number.isInteger(h.oldest_ready_seconds)?"最久等待 "+duration(h.oldest_ready_seconds):""].filter(Boolean).join(" · ");
  }catch(e){$("dm-health").textContent="通知队列状态读取失败："+e.message;}
 }catch(e){$("dm-log-status").textContent="刷新失败："+e.message;}
 finally{activePolls.delete("dmLog");$("dm-reload").disabled=false;}
}
$("dm-reload").onclick=dmLog;$("dm-history").addEventListener("toggle",()=>{if($("dm-history").open&&visibleView("view-notify-view")&&notifyPane==="feishu")dmLog();});
function logQuery(){return new URLSearchParams({q:$("log-query").value,level:$("log-level").value,mode:"all",task:$("log-task").value,limit:$("log-limit").value}).toString();}
let logGeneration=0,logSearchTimer=null,logController=null,logClearing=false,logIssues=null;
function renderLogIssues(summary){
 const panel=$("log-issues"),body=$("log-issues-rows");
 panel.hidden=!summary;
 if(!summary){logIssues=null;body.replaceChildren();return;}
 if(JSON.stringify(logIssues)===JSON.stringify(summary))return;
 logIssues=summary;body.replaceChildren();
 $("log-issues-count").textContent="· "+summary.issue_groups+" 类";
 $("log-issues-scope").textContent="筛选日志："+summary.scanned+" 条"+(summary.issue_groups>summary.issues.length?" · 显示最近 "+summary.issues.length+" 类":"");
 for(const item of summary.issues)tr(body,[item.platform,item.area,item.reason,item.count,item.first,item.last]);
 if(!summary.issues.length)tr(body,["—","—","未见已识别异常","0","—","—"]);
 $("log-issues-export").disabled=!summary.issues.length;
}
$("log-issues-export").onclick=()=>{
 if(!logIssues?.issues.length)return;
 const header="MediaHub 问题摘要 · 当前筛选 "+logIssues.scanned+" 条 · 共 "+logIssues.issue_groups+" 类，列出 "+logIssues.issues.length+" 类";
 const text=[header,...logIssues.issues.map(i=>i.platform+" · "+i.area+" · "+i.reason+" · "+i.count+" 次 · "+i.first+" 至 "+i.last)].join("\n");
 const url=URL.createObjectURL(new Blob([text],{type:"text/plain;charset=utf-8"}));
 const link=el("a","");link.href=url;link.download="mediahub-issues.txt";link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
};
function cancelLogRead(){clearTimeout(logSearchTimer);logSearchTimer=null;logGeneration++;logController?.abort();logController=null;$("log-view").setAttribute("aria-busy","false");}
async function logLoad(){clearTimeout(logSearchTimer);if(logClearing||!visibleView("view-logs-view"))return;logController?.abort();const controller=new AbortController();logController=controller;const seq=++logGeneration,query=logQuery();$("log-status").textContent="读取中…";$("log-view").setAttribute("aria-busy","true");try{const data=await request("/api/logs?"+query+"&summary=1",{signal:controller.signal});if(seq!==logGeneration||query!==logQuery())return;const lines=Array.isArray(data)?data:data.lines;renderLogIssues(Array.isArray(data)?null:data.summary);const content=lines.map(line=>{const detailed=line.indexOf(" INFO detail ");if(detailed>=0){try{const d=JSON.parse(line.slice(detailed+13));return line.slice(0,detailed)+" INFO "+d.task+" / "+d.stage+"\n  "+Object.entries(d).filter(([k])=>!["task","stage"].includes(k)).map(([k,v])=>k+"="+v).join(" · ");}catch(_){return line;}}const marker=line.indexOf(" ERROR failure ");if(marker<0)return line;try{const d=JSON.parse(line.slice(marker+15));const stack=(d.stack||[]).map(f=>f.file+":"+f.line+" "+f.function).join(" → ");return line.slice(0,marker)+" ERROR "+d.message+"\n  "+errorContext(d)+"\n  "+[d.exception,d.http_status&&"HTTP "+d.http_status,d.provider_code&&"服务错误码 "+d.provider_code,stack].filter(Boolean).join(" · ");}catch(e){return line;}}).join("\n\n")||"暂无日志";if($("log-view").textContent!==content)$("log-view").textContent=content;$("log-status").textContent=lines.length+" 条 · 历史日志保留7天";}catch(e){if(seq===logGeneration&&!controller.signal.aborted)$("log-status").textContent="读取失败，保留上次结果："+e.message;}finally{if(logController===controller){logController=null;$("log-view").setAttribute("aria-busy","false");}}}
$("log-refresh").onclick=logLoad;$("log-level").onchange=$("log-task").onchange=$("log-limit").onchange=logLoad;$("log-query").oninput=()=>{cancelLogRead();logSearchTimer=setTimeout(logLoad,250);};$("log-query").onkeydown=e=>{if(e.key==="Enter"){e.preventDefault();logLoad();}};$("log-export").onclick=()=>{location.href="/api/logs/export?"+logQuery();};$("log-clear").onclick=async()=>{if(logClearing||!confirm("清理 MediaHub 系统日志？"))return;logClearing=true;$("log-clear").disabled=true;cancelLogRead();$("log-status").textContent="清理中…";let cleared=false;try{await request("/api/logs/clear",{method:"POST"});cleared=true;}catch(e){$("log-status").textContent=e.message;}finally{logClearing=false;$("log-clear").disabled=false;}if(cleared)await logLoad();};
let maintenanceManaged=false, stagedFile="", stagedPreferences="", maintenancePending=false, maintenancePolling=false, maintenanceBusy=false, maintenanceLoading=false;
let backupCount=0,backupCanDelete=false;
function updatePreferenceKey(){return JSON.stringify([$("update-channel").value,$("update-proxy").value.trim().replace(/\/+$/,"")]);}
function maintenanceCanInstall(){return maintenanceManaged&&!!stagedFile&&stagedPreferences===updatePreferenceKey();}
function maintenanceButtons(disabled){const busy=disabled||maintenanceBusy||maintenancePending||maintenanceLoading||!updaterPrefsLoaded;for(const id of ["update-stage","backup-create","backup-auto","update-channel","update-proxy"])$(id).disabled=busy;const canInstall=maintenanceCanInstall();$("update-install").hidden=!canInstall;$("update-install").disabled=busy||!canInstall;$("backup-cleanup").disabled=busy||!backupCanDelete||backupCount<=3;$("update-stage").textContent=canInstall?"重新检查":"检查并下载";$("update-stage").classList.toggle("primary",!canInstall);$("update-install").classList.toggle("primary",canInstall);for(const b of $("backup-list").querySelectorAll("button"))b.disabled=busy||b.dataset.available!=="true";}
let updaterPrefsLoaded=false;
async function maintenanceLoad(){if(maintenanceLoading)return;maintenanceLoading=true;maintenanceButtons(true);try{const data=await request("/api/maintenance");$("version").textContent="v"+data.version;if(!updaterPrefsLoaded&&data.update_preferences){$("update-channel").value=data.update_preferences.channel;$("update-proxy").value=data.update_preferences.proxy;updaterPrefsLoaded=true;}maintenanceManaged=!!data.managed;stagedFile=data.update?.staged?data.update.filename:"";stagedPreferences=stagedFile&&data.update_preferences?JSON.stringify([data.update_preferences.channel,data.update_preferences.proxy||""]):"";$("backup-auto").checked=!!data.schedule?.enabled;const box=$("backup-list");box.replaceChildren();backupCount=data.backup_total??data.backups.length;backupCanDelete=data.can_delete_backups===true;$("backup-count").textContent=backupCount?"· "+backupCount+" 份":"";for(const [i,b] of data.backups.entries()){const row=tr(box,[new Date(b.created_at).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false}),(b.automatic?"自动":"手动")+" · "+b.files.length+" 个数据库"]);row.firstElementChild.title=b.id;const cell=el("td","");const actions=el("div","","button-group");const button=el("button","恢复");button.onclick=()=>restoreBackup(b.id);button.dataset.available=String(maintenanceManaged&&b.files.some(f=>["metrics.sqlite","reports.sqlite"].includes(f.file)));actions.append(button);if(backupCanDelete){const del=el("button","删除","danger-action");del.onclick=()=>deleteBackups(b.id);del.dataset.available=String(i!==0);if(i===0)del.title="保留最新备份";actions.append(del);}cell.append(actions);row.append(cell);}if(!data.backups.length)tr(box,["暂无备份","—","—"]);const state=data.maintenance;if(state){if(maintenancePending||!$("maintenance-message").textContent)$("maintenance-message").textContent=state.message;if(maintenancePending&&["completed","failed","cancelled"].includes(state.state)){maintenancePending=false;maintenanceButtons(false);if(state.state==="completed"){location.reload();return;}}}}catch(e){if(!maintenancePending)$("maintenance-message").textContent=e.message;}finally{maintenanceLoading=false;maintenanceButtons(maintenancePending);}}
async function maintenance(action){if(maintenanceBusy||maintenancePending||maintenanceLoading||!updaterPrefsLoaded)return;maintenanceBusy=true;if(action==="stage"){stagedFile="";stagedPreferences="";}maintenanceButtons(true);$("maintenance-message").textContent=action==="stage"?"正在检查更新并校验下载包…":"正在备份…";try{const payload={channel:$("update-channel").value,proxy:$("update-proxy").value.trim()};const r=await postJSON("/api/maintenance/"+action,payload);if(action!=="backup"){stagedFile=r.staged?r.filename:"";stagedPreferences=stagedFile?updatePreferenceKey():"";}$("maintenance-message").textContent=action==="backup"?"已备份 "+r.files.length+" 个数据库："+r.id:r.staged?"下载及校验完成："+r.filename+(maintenanceManaged?"；可安装并重启":"；停止服务后执行 python -m mediahub.install_update install data/updates/"+r.filename+" --stopped"):r.available?"发现版本 "+r.tag+" · "+Math.ceil(r.size/1024)+" KiB":r.message||"当前版本无需更新";if(action==="backup"){await maintenanceLoad();$("maintenance-message").textContent="已备份："+r.id;}}catch(e){$("maintenance-message").textContent=e.message;}finally{maintenanceBusy=false;maintenanceButtons(false);}}
async function submitMaintenance(action,payload){if(maintenanceBusy||maintenancePending||maintenanceLoading||!updaterPrefsLoaded)return;maintenancePending=true;maintenanceButtons(true);try{const r=await postJSON("/api/maintenance/"+action,{...payload,confirm:true});$("maintenance-message").textContent=r.message+"。服务可能暂时断开，请勿关闭托盘。";pollMaintenance();}catch(e){maintenancePending=false;maintenanceButtons(false);$("maintenance-message").textContent=e.message;}}
async function pollMaintenance(){if(maintenancePolling)return;maintenancePolling=true;for(let i=0;i<120&&maintenancePending;i++){await new Promise(resolve=>setTimeout(resolve,3000));await maintenanceLoad();}maintenancePolling=false;if(maintenancePending)$("maintenance-message").textContent="仍未连接服务。请检查托盘和 data/logs/maintenance.log。";}
function updateMaintenanceTop(){const header=document.querySelector("body>header");const nav=document.querySelector(".sidebar");const sticky=nav&&getComputedStyle(nav).position==="sticky"&&innerWidth<=900?nav.offsetHeight:0;document.documentElement.style.setProperty("--maintenance-top",((header?.offsetHeight||58)+sticky+8)+"px");}
if(typeof ResizeObserver!=="undefined"){const observer=new ResizeObserver(updateMaintenanceTop);observer.observe(document.querySelector("body>header"));observer.observe(document.querySelector(".sidebar"));}
window.addEventListener("resize",updateMaintenanceTop);updateMaintenanceTop();
async function deleteBackups(id=null){if(maintenanceBusy||maintenancePending||maintenanceLoading||!backupCanDelete)return;if(!confirm(id?"永久删除这份历史备份？当前数据库不受影响。":"清理所有旧备份，仅保留最近3份？当前数据库不受影响。"))return;maintenanceBusy=true;maintenanceButtons(true);$("maintenance-message").textContent="正在清理历史备份…";try{const r=await postJSON("/api/maintenance/"+(id?"backup-delete":"backup-cleanup"),{confirm:true,...(id?{id}:{})});await maintenanceLoad();$("maintenance-message").textContent="已删除 "+r.removed.length+" 份备份，剩余 "+r.remaining+" 份"+(r.skipped.length?"；"+r.skipped.length+" 份因文件异常未删除":"");}catch(e){$("maintenance-message").textContent=e.message;}finally{maintenanceBusy=false;maintenanceButtons(false);}}
$("backup-cleanup").onclick=()=>deleteBackups();
function restoreBackup(id){if(confirm("将恢复作品数据和报告至此备份。现有数据会先备份；私信投递记录不回退。服务将暂时停止，继续？"))submitMaintenance("restore",{id});}
for(const id of ["update-channel","update-proxy"])$(id).addEventListener("change",async()=>{if(maintenanceBusy||maintenancePending)return;maintenanceBusy=true;stagedFile="";maintenanceButtons(true);try{await postJSON("/api/maintenance/preferences",{channel:$("update-channel").value,proxy:$("update-proxy").value.trim()});$("maintenance-message").textContent="更新设置已保存";}catch(e){$("maintenance-message").textContent=e.message;}finally{maintenanceBusy=false;maintenanceButtons(false);}});
$("update-channel").onchange=()=>maintenanceButtons(false);$("update-proxy").oninput=()=>maintenanceButtons(false);
$("update-install").onclick=()=>{if(maintenanceCanInstall()&&confirm("安装已校验的更新包并重启服务？当前任务可能中断。"))submitMaintenance("install",{filename:stagedFile});};
$("backup-auto").onchange=async()=>{const enabled=$("backup-auto").checked;if(maintenanceBusy||maintenancePending||maintenanceLoading||!updaterPrefsLoaded){$("backup-auto").checked=!enabled;return;}maintenanceBusy=true;maintenanceButtons(true);try{await postJSON("/api/maintenance/schedule",{enabled});$("maintenance-message").textContent=enabled?"每日自动备份已开启，保留最近14份自动备份。":"每日自动备份已关闭。";}catch(e){$("backup-auto").checked=!enabled;$("maintenance-message").textContent=e.message;}finally{maintenanceBusy=false;maintenanceButtons(false);}};
$("update-stage").onclick=()=>maintenance("stage");$("backup-create").onclick=()=>maintenance("backup");
let settingsPane="model",notifyPane="feishu",modelLoaded=false,modelLoading=false,modelSaving=false,modelReadPending=null,networkConfigurable=false,networkBusy=false,networkLoaded=false;
const settingsControls=[...document.querySelectorAll("#settings-sections [data-settings-pane]")];
function selectSettings(pane){
 if(!settingsControls.some(b=>b.dataset.settingsPane===pane)||pane==="network"&&!networkConfigurable)pane="model";
 settingsPane=pane;
 for(const button of settingsControls){
  const selected=button.dataset.settingsPane===pane;
  $(button.getAttribute("aria-controls")).hidden=!selected;
  button.setAttribute("aria-pressed",String(selected));
 }
 if(pane==="notifications")selectNotifications(notifyPane);
 else if(pane==="network"&&!networkBusy)networkLoad();
 else if(pane==="maintenance"&&!maintenanceBusy)maintenanceLoad();
 else if(pane==="model"&&!modelLoading){if(modelLoaded)sharedAIStatus();else modelLoad();}
}
