// Pure, bounded read of the open first-party notification panel. No actions,
// network calls, private application state, cookies or cross-origin frames.
() => {
 const missing = state => ({state, rows:[]});
 if (location.origin!=="https://www.douyin.com" || window!==window.top || !document.body) return missing("wrong_page");
 const clean = s => s.replace(/\s+/gu," ").trim();
 const visible = n => {
  if (!n || n.closest('[hidden],[inert],[aria-hidden="true"]')) return false;
  const r=n.getBoundingClientRect();
  if (!(r.width&&r.height) || r.right<=0 || r.bottom<=0 || r.left>=innerWidth || r.top>=innerHeight) return false;
  if(n.checkVisibility && !n.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}))return false;
  const s=getComputedStyle(n);
  if(s.display==="none"||s.visibility!=="visible")return false;
  // A scroll list can keep rows mounted outside its visible clip.
  for(let a=n.parentElement;a&&a!==document.body;a=a.parentElement){
   const style=getComputedStyle(a),clip=a.getBoundingClientRect();
   if(style.overflowY!=="visible"&&(r.bottom<=clip.top||r.top>=clip.bottom))return false;
   if(style.overflowX!=="visible"&&(r.right<=clip.left||r.left>=clip.right))return false;
  }
  return true;
 };
 // Exact, visible labels. Never accept action phrases or an unread bubble
 // alone as evidence that the page contains an interaction panel.
 const titles=[],filters=[];
 const walk=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
 let node, visits=0;
 while ((node=walk.nextNode()) && ++visits<=12000) {
  if(node.length>18)continue;
  const s=clean(node.nodeValue);
  if(s!=="互动消息"&&s!=="全部消息")continue;
  const n=node.parentElement;
  if(!visible(n)||n.closest("script,style,template,input,textarea"))continue;
  (s==="互动消息"?titles:filters).push(n);
 }
 if (visits>12000) return missing("incomplete");
 const roots=new Set();
 const atoms=new Map([["评论了你的作品","mentions"],["回复了你的评论","mentions"],
  ["赞了你的评论","likes"],["收藏了你的作品","likes"],["赞了你的作品","likes"],["关注了你","connections"],["在发布作品时提到了你","mentions"]]);
 const date= /^(?:刚刚|昨天|前天|今天|\d{1,3}\s*(?:分钟|小时|天)前|(?:今天|昨天|前天)\s*(?:[01]?\d|2[0-3]):[0-5]\d|(?:[01]?\d|2[0-3]):[0-5]\d|(?:\d{4}[-./年])?\d{1,2}[-./月]\d{1,2}日?(?:\s+(?:[01]?\d|2[0-3]):[0-5]\d)?)$/u;
 const act = s => {
  for(const [label,category] of atoms){
   if (s===label)return {label,category,tail:""};
   if(s.startsWith(label)){
    const rest=s.slice(label.length).trim();
    if(date.test(rest))return {label,category,tail:rest};
   }
  }
 };
 const selector='li,[role="listitem"],article,[data-notice-id]';
 const rowMarkers = (r, matches) => matches.filter(m=>r.contains(m.n));
 const candidates=new Map();
 const findMarkers = root => {
  if(candidates.has(root))return candidates.get(root);
  const markers=[],w=document.createTreeWalker(root,NodeFilter.SHOW_TEXT);
  // Refuse oversized or ambiguous panels, rather than scanning the whole feed.
  let t, k=0;
  while((t=w.nextNode())&&++k<=3200){
   if(t.length>65)continue;
   const a=act(clean(t.nodeValue)), n=t.parentElement;
   if(a && visible(n) && !n.closest('button,[role="button"],nav'))markers.push({...a,n});
  }
  const result=k>3200?null:markers;
  candidates.set(root,result);return result;
 };
 for(const title of titles){
  for(let n=title,depth=0;n&&depth++<10;n=n.parentElement){
   if(n.matches('body,html,main,nav,header,#root,#app,[role="main"],[role="navigation"]'))break;
   if(!filters.some(f=>n.contains(f)))continue;
   const r=n.getBoundingClientRect();
   // Do not use a shared ancestor covering the entire desktop profile.
   if(innerWidth>=720 && r.width>Math.max(innerWidth*0.8,640))break;
   const m=findMarkers(n);
   if(m && (m.length || /(?:暂无互动消息|暂无消息|没有更多消息)/u.test(n.innerText||""))){roots.add(n);break;}
  }
 }
 if(!roots.size)return missing(titles.length?"unverified":"closed");
 if(roots.size!==1)return missing("unverified");
 const root=[...roots][0], marks=findMarkers(root);
 const badges=new Set(["粉丝","你的关注","朋友","互相关注","已关注","回关","关注","回复"]);
 const textParts=r=>{
  const result=[],walker=document.createTreeWalker(r,NodeFilter.SHOW_TEXT);
  let t,k=0;
  while((t=walker.nextNode())&&++k<=160){
   const n=t.parentElement;
   if(n.closest('button,[role="button"],[aria-hidden="true"],script,style,template')||!visible(n))continue;
   const s=clean(t.nodeValue);if(s&&!badges.has(s))result.push(s);
  }
  return k<=160?result:[];
 };
 const rows=[],used=new Set();
 for(const m of marks.slice(0,60)){
  for(let n=m.n,depth=0;n&&n!==root&&depth++<10;n=n.parentElement){
   if(rowMarkers(n,marks).length!==1)break;
   if (used.has(n)||n.contains(titles[0])||filters.some(f=>n.contains(f)))break;
   // Capture a coherent row, not just the caption next to its action. Generic
   // cards require a profile link/avatar or at least two sibling notice cards.
   const parent=n.parentElement;
   const grouped=parent.children.length<=100 && [...parent.children].some(s=>s!==n&&rowMarkers(s,marks).length===1);
   if(!n.matches(selector)&&!n.querySelector('a[href^="/user/"],img')&&!grouped)continue;
   const parts=textParts(n), action=parts.findIndex(p=>!!act(p));
   if(action<1)continue;
   const actor=parts[0];
   if(!actor || actor.length>80 || date.test(actor)||/^[#@「]/u.test(actor))continue;
   const times=[...new Set([m.tail,...parts.filter(s=>date.test(s))].filter(Boolean))];
   if(times.length!==1)continue;
   const content=action===1?parts.slice(action+1):parts.slice(1,action);
   const body=m.category==="mentions"?content.filter(s=>!date.test(s)).join(" ").slice(0,360):"";
   rows.push({actor,action:m.label,body,category:m.category,time_label:times[0]});
   used.add(n);break;
  }
  if(rows.length>=30)break;
 }
 const isEmpty=(root.innerText||"").split(/\n/u).some(s=>["暂无互动消息","暂无消息"].includes(s.trim()));
 return {state:rows.length?"rows":(!marks.length&&isEmpty?"empty":"unverified"),rows};
}
