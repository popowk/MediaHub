"""Read a bounded selection of creator analytics through the guarded local bridge."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import asyncio
import json
import logging
import re
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from . import catalog
from .local_report import ZONE, period, published, rolling_note, scope
from .report_analytics import (QUALITY, TRAFFIC, home, overview_panel, panel_labels,
                               traffic_cards)

ORIGIN="https://creator.douyin.com"
HOME="/creator-micro/home"
_LOCK=threading.Lock()
_READER=14
_PAID_RECHECK_AGE=6*3600
_SOURCE_LAYOUTS=("share_rows","adjacent_title","multiple_titles","exact_after_tab","marker_text")
# Includes the native queue wait behind other creator reads. This is a
# local socket deadline, not a longer page wait or extra platform attempt.
_REPORT_READ_TIMEOUT=130

# Read a bounded set of small, visible metric cards in the verified document.
# No storage, navigation or direct network calls. Only an explicit post-expansion
# pass may bring the adjacent source into view. Never log titles or page text.
_CARD_PROBE=r"""({home,labels,traffic,reveal=false})=>{
    const tidy=s=>s.normalize('NFKC').replace(/[\s\u200b-\u200d\ufeff]/g,'').toLowerCase();
    const visible=e=>e.getClientRects().length && getComputedStyle(e).visibility==='visible' &&
        (home || !e.closest('a')) && !e.closest('form,dialog,[role=dialog],[aria-hidden=true],nav,aside,[contenteditable=true]');
    const apps=[...document.querySelectorAll('div[id^="garfish_app_for_creator_mono_pc"]')].filter(visible);
    if(!home && apps.length>1)return {};
    let root=home ? document.body : (apps[0] || document.body);
    const sourceName=/^(?:流量来源|额外流量|来源分布|流量来源分布|播放来源|播放来源分布|流量来源分析)$/;
    const otherScope=/同类作品|其他作品|作品对比|对标|同行|行业均值|平均水平|昨日|今日|近\s*\d+\s*[天日]|过去\s*\d+\s*[天日]/;
    let panel,paneId,paneLabel,activeTab,activePane=false,tabActive=false,adjacentSource=false;
    if(traffic){
        const tabs=[...root.querySelectorAll('[role=tab],.semi-tabs-tab,.ant-tabs-tab')]
            .filter(e=>visible(e) && tidy(e.innerText)==='流量分析');
        const selected=tabs.filter(t=>!tabs.some(child=>child!==t && t.contains(child)));
        if(selected.length===1){
            const t=selected[0];
            let id=t.getAttribute('aria-controls');
            if(t.getAttribute('aria-selected')==='false')return {inactive:true};
            const tablist=t.closest('[role=tablist],.semi-tabs-bar,.ant-tabs-nav');
            if(tablist && [...tablist.querySelectorAll('[role=tab][aria-selected=true]')].filter(visible).length>1)
                return {inactive:true};
            tabActive=t.matches('[aria-selected=true],.semi-tabs-tab-active,.ant-tabs-tab-active');
            if(tabActive && !id)activeTab=t;
            // Some views declare only the reverse tab-panel relationship.
            // Require a unique visible panel, the exact active tab and a
            // stable id so expansion remains scoped to the same view.
            if(!id && t.matches('[aria-selected=true],.semi-tabs-tab-active,.ant-tabs-tab-active') &&
               /^[A-Za-z0-9_:-]{1,100}$/.test(t.id)){
                const linked=[...root.querySelectorAll('[role=tabpanel][aria-labelledby="'+t.id+'"]')].filter(visible);
                if(linked.length){
                    if(linked.length!==1 || document.querySelectorAll('[id="'+t.id+'"]').length!==1)
                        return {inactive:true};
                    id=linked[0].id;
                    if(!id){
                        root=linked[0];
                        activePane=true;
                        paneLabel=t.id;
                        panel=root.innerText.slice(0,60000);
                    }
                }
            }
            if(id){
                if(!/^[A-Za-z0-9_:-]{1,100}$/.test(id))return {inactive:true};
                const panes=root.querySelectorAll('[id="'+id+'"]');
                if(panes.length!==1 || !visible(panes[0]) || (t.id && panes[0].hasAttribute("aria-labelledby") &&
                   !panes[0].getAttribute("aria-labelledby").split(/\s+/).includes(t.id)))return {inactive:true};
                root=panes[0];
                if(t.matches('[aria-selected=true],.semi-tabs-tab-active,.ant-tabs-tab-active')){
                    paneId=id;
                    activePane=true;
                }
                panel=root.innerText.slice(0,60000);
            }else if(!activePane && t.matches('[aria-selected=true],.semi-tabs-tab-active,.ant-tabs-tab-active')){
                const family='.semi-tabs,.ant-tabs';
                const owner=t.closest(family);
                const bar=t.closest('[role=tablist],.semi-tabs-bar,.ant-tabs-nav');
                if(owner && bar && bar.closest(family)===owner){
                    const marked=[...bar.querySelectorAll('[role=tab][aria-selected=true],.semi-tabs-tab-active,.ant-tabs-tab-active')].filter(visible);
                    const selected=marked.filter(t=>!marked.some(child=>child!==t && t.contains(child)));
                    const panes=[...owner.querySelectorAll('.semi-tabs-pane-active,.ant-tabs-tabpane-active')]
                        .filter(p=>p.closest(family)===owner && visible(p));
                    if(selected.length===1 && selected[0]===t && panes.length===1 &&
                            !panes[0].hasAttribute('aria-labelledby') && !panes[0].contains(bar)){
                        root=panes[0];
                        if(root.id && /^[A-Za-z0-9_:-]{1,100}$/.test(root.id) &&
                            document.querySelectorAll('[id="'+root.id+'"]').length===1)paneId=root.id;
                        activePane=true;
                        panel=root.innerText.slice(0,60000);
                    }
                }
                // An unlinked source card is evidence only inside this work's
                // micro-app, immediately after its own uniquely selected tab bar.
                if(!activePane && apps.length===1 && tablist && apps[0].contains(tablist) &&
                   tablist.parentElement && apps[0].contains(tablist.parentElement)){
                    const siblings=[...tablist.parentElement.children].filter(visible);
                    const block=tablist.nextElementSibling;
                    const marked=[...tablist.querySelectorAll('[role=tab][aria-selected=true],.semi-tabs-tab-active,.ant-tabs-tab-active')].filter(visible);
                    const current=marked.filter(a=>!marked.some(b=>a!==b && a.contains(b)));
                    if(siblings.length===2 && siblings[0]===tablist && siblings[1]===block &&
                       current.length===1 && current[0]===t && block.innerText.length<=6500 &&
                       !block.matches('[role=tabpanel],[role=tablist],form,nav,aside,figure,[inert],[data-state=inactive],[aria-selected=false]') &&
                       !block.querySelector('section,article,[role=region],[role=tabpanel],[role=tablist],.semi-tabs-bar,.ant-tabs-nav') &&
                       !otherScope.test(block.innerText+' '+(block.getAttribute('aria-label')||''))){
                        const first=block.firstElementChild;
                        const heading=first && first.matches('h1,h2,h3,h4,h5,h6,[role=heading]') && visible(first) &&
                            sourceName.test(tidy(first.innerText));
                        const described=block.getAttribute('aria-labelledby');
                        const foreign=block.id && [...document.querySelectorAll('[aria-controls]')].some(e=>
                            e!==t && (e.getAttribute('aria-controls')||'').split(/\s+/).includes(block.id));
                        if((heading || sourceName.test(tidy(block.getAttribute('aria-label')||''))) &&
                           (!described || (heading && first.id===described && document.getElementById(described)===first)) && !foreign){
                            root=block;
                            activePane=adjacentSource=true;
                            if(root.id && /^[A-Za-z0-9_:-]{1,100}$/.test(root.id) &&
                               document.querySelectorAll('[id="'+root.id+'"]').length===1)paneId=root.id;
                            panel=root.innerText;
                        }
                    }
                }
            }
        }
    }
    const names=new Set(labels.map(tidy)), hits=[], dates=[];
    const period=/^(?:(?:近|最近|过去)7[天日]|上周|本周|昨日|今日|昨天|近30[天日]|过去30[天日])$/;
    const range=/^(?:(?:统计|数据)周期:?)?\d{4}[年./-]\d{1,2}[月./-]\d{1,2}日?(?:至|到|~|–|—|-)(?:\d{4}[年./-])?\d{1,2}[月./-]\d{1,2}日?$/;
    const rolling=/^(?:近|最近|过去)7[天日]$/;
    const heading=/^(?:账号数据(?:概览)?|账号概览|数据概览|数据总览|核心数据|数据中心)$/;
    function markOf(s){
        if(period.test(s)||range.test(s))return s;
        const part=s.match(/(?:近|最近|过去)7[天日]/);
        if(!part)return '';
        const before=s.slice(0,part.index), after=s.slice(part.index+part[0].length);
        return ((!before && heading.test(after)) ||
            (!after && heading.test(before.replace(/:$/,''))) ||
            (before.endsWith('(') && after===')' && heading.test(before.slice(0,-1)))) ? part[0] : '';
    }
    const walker=document.createTreeWalker(root,NodeFilter.SHOW_ELEMENT);
    for(let n=0,e; n<4500 && (e=walker.nextNode());n++){
        if(e.childElementCount>8 || e.textContent.length>64)continue;
        const s=tidy(e.textContent);
        // A metric and its value may share one text node on compact pages.
        const name=names.has(s)?s:(home && e.childElementCount===0 ?
            s.replace(/:?[+\-−]?[\d,.]+(?:万|次|人)?$/,''):'');
        const mark=home && markOf(s);
        if(!(names.has(name) || mark) || !visible(e))continue;
        if(tidy(e.innerText||'')!==s)continue;
        if(names.has(name))hits.push([e,name]);
        else dates.push([e,mark]);
        if(dates.length>40 || hits.length>128)return {};
    }
    let box=root, result={...(panel===undefined?{}:{panel}), cards:[], labels:[...new Set(hits.map(h=>h[1]))]};
    if(traffic)result.tabActive=tabActive;
    // A work can render the traffic cards directly, without a tabpanel.
    // Only read compact groups after the active tab, never the document or
    // the entire app. A second active view or a comparison disqualifies it.
    const flat=[];
    let flatTable;
    if(!activePane && activeTab && apps.length===1 && root===apps[0] &&
       ![...root.querySelectorAll('[role=tabpanel],.semi-tabs-pane,.ant-tabs-tabpane')].some(visible)){
        const marked=[...root.querySelectorAll('[role=tab][aria-selected=true],.semi-tabs-tab-active,.ant-tabs-tab-active')].filter(visible);
        const active=marked.filter(a=>!marked.some(b=>a!==b && a.contains(b)));
        const after=e=>!!(activeTab.compareDocumentPosition(e)&Node.DOCUMENT_POSITION_FOLLOWING) &&
            !activeTab.contains(e) && !e.closest('a,form,dialog,[role=tab],[role=tablist],[aria-labelledby],nav,aside,[contenteditable=true]');
        const quality=s=>/^(?:平均(?:播放|观看)时长(?:\((?:s|秒)\))?|(?:作品|视频)?完播率(?:\(%\))?|2(?:秒|s)跳出率(?:\(%\))?)$/.test(s);
        const metrics=hits.filter(([e,k])=>quality(k) && after(e));
        if(active.length===1 && active[0]===activeTab && new Set(metrics.map(([,k])=>k)).size>=2){
            const groups=new Set(),sources=new Set();
            for(const [el] of metrics){
                for(let p=el,d=0;p && p!==root && d<9;p=p.parentElement,d++){
                    if(!after(p) || p.innerText.length>2500 || otherScope.test(p.innerText) ||
                       p.querySelector('[role=tab],form,[role=dialog],table,[role=table]'))break;
                    if(new Set(metrics.filter(([n])=>p.contains(n)).map(([,k])=>k)).size>=2){
                        groups.add(p);break;
                    }
                }
            }
            if(groups.size===1){
                const group=[...groups][0];
                flat.push(group);
                // Count markers separately from verified data. Never read
                // a value from the app-wide text, even with one paid label.
                const surface=tidy(root.innerText.slice(0,60001));
                result.sourceMarker=/流量来源|额外流量|来源分布|播放来源/.test(surface);
                result.paidMarker=/dou\+/.test(surface);
                if(result.sourceMarker)result.sourceLayout='marker_text';
                // A flat work view has no pane to search. Its source table
                // must neighbour the quality group in the same local tab widget.
                const bar=activeTab.closest('[role=tablist],.semi-tabs-bar,.ant-tabs-nav');
                const foreign='[inert],[data-state=inactive],[aria-selected=false],'+
                    '[data-item-id],[data-aweme-id],[data-work-id],[data-video-id],'+
                    '[role=tabpanel],[role=tablist],[aria-labelledby],aside,nav,figure,form,dialog,a';
                const notThisWork=/对比|比较|对照|同类|同行|行业|推荐作品|热门作品|其他作品|其他视频|其他账号|作品列表|作品排行|历史作品|上周|本周|上月|本月/;
                // The nearest common wrapper can contain more than one
                // work section. Do not jump across an intervening title,
                // another tab or a sibling with an independent work ID.
                const sameSection=(e,scopedRow=false)=>{
                    let branch=e;
                    while(branch.parentElement && !branch.parentElement.contains(group))branch=branch.parentElement;
                    const owner=branch.parentElement;
                    if(!owner || !root.contains(owner) || owner.children.length>48)return false;
                    const siblings=[...owner.children].filter(n=>visible(n) || getComputedStyle(n).display==='contents');
                    const a=siblings.findIndex(n=>n.contains(group)),b=siblings.indexOf(branch);
                    if(a<0 || b<0 || a===b)return false;
                    return siblings.slice(Math.min(a,b)+1,Math.max(a,b)).every(n=>{
                        const t=n.innerText+' '+(n.getAttribute('aria-label')||'');
                        const boundary='h1,h2,h3,h4,h5,h6,[role=heading],[role=tab],'+foreign;
                        if(scopedRow){
                            const cross='[data-item-id],[data-aweme-id],[data-work-id],[data-video-id],[role=tab],[role=tabpanel]';
                            if(n.matches(cross) || n.querySelector(cross) || notThisWork.test(t) || otherScope.test(t))return false;
                            const title='h1,h2,h3,h4,h5,h6,[role=heading]';
                            return [n,...n.querySelectorAll(title)].filter(q=>q.matches(title) && visible(q)).every(q=>
                                sourceName.test(tidy(q.innerText)) || /^(?:播放趋势|流量趋势|播放分析|核心指标|流量分析|观看分析|观众来源)$/.test(tidy(q.innerText)));
                        }
                        return sourceName.test(tidy(t)) || (!notThisWork.test(t) && !otherScope.test(t) &&
                            !n.matches(boundary) && !n.querySelector(boundary));
                    });
                };
                const host=group.parentElement;
                if(bar && host && host.children.length<=32 &&
                   (bar.parentElement===host || bar.nextElementSibling===host)){
                    const siblings=[...host.children].filter(visible);
                    // A source breakdown can be visible even when no paid
                    // channel is listed. Use only the next local section with
                    // a unique heading and independent labelled share rows.
                    // Percentages prove the section, never a paid play count.
                    const next=siblings[siblings.indexOf(group)+1];
                    // A single bounded viewport change after expansion lets a
                    // lazy source section mount before the existing last probe.
                    // Never scroll a second tab, comparison or unrelated work.
                    if(reveal && next && siblings.includes(group) && after(next) &&
                       /^(?:SECTION|DIV|ARTICLE)$/.test(next.tagName) && !next.closest(foreign) &&
                       !next.querySelector(foreign+',button,input,[role=button],[role=tab]') &&
                       next.getBoundingClientRect().top>=innerHeight && next.innerText.length<=2500 &&
                       !otherScope.test(next.innerText) && !notThisWork.test(next.innerText+' '+(next.getAttribute('aria-label')||'')) &&
                       (sourceName.test(tidy(next.innerText).replace(/(?:加载中|正在加载)(?:\.{3})?$/,'')) ||
                        (!tidy(next.innerText) && sourceName.test(tidy(next.getAttribute('aria-label')||''))))){
                        next.scrollIntoView({block:'center',behavior:'instant'});
                        result.sourceRevealed=true;
                    }
                    if(next && siblings.includes(group) && after(next) && next.innerText.length<=2500 &&
                       /^(?:SECTION|DIV|ARTICLE)$/.test(next.tagName) && next.querySelectorAll('*').length<=300 &&
                       !next.closest(foreign) && !next.querySelector(foreign+',table,[role=table],button,[role=button]') &&
                       !otherScope.test(next.innerText) && !notThisWork.test(next.innerText+' '+(next.getAttribute('aria-label')||''))){
                        // Some flat layouts use one text node for the title,
                        // channel and amount. Require the entire local card,
                        // a single label and an exact play unit, never spend.
                        const inline=next.innerText.normalize('NFKC').trim();
                        if(root.innerText.length<=60000 && (surface.match(/dou\+/g)||[]).length===1 &&
                           !next.querySelector('[hidden],[aria-hidden=true],input,textarea,[role=tab]') &&
                           /^额外流量\s*:?\s*DOU\s*\+\s*投放\s*:?\s*(?:带来|贡献|新增|获得)?\s*(?:0|[1-9]\d{0,14}|[1-9]\d{0,2}(?:,\d{3}){1,4})\s*次\s*播放(?:量)?$/i.test(inline)){
                            result.paidRow=true;
                            result.sourceHeading=true;
                            result.cards.push(['DOU+投放',inline]);
                        }
                        const titleNodes=[...next.querySelectorAll('h1,h2,h3,h4,h5,h6,[role=heading],:scope > div,:scope > span,:scope > p,:scope > header:first-child')]
                            .filter(e=>visible(e) && (e.matches('h1,h2,h3,h4,h5,h6,[role=heading]') ||
                                (e.matches('header') && sourceName.test(tidy(e.innerText))) ||
                                (!e.children.length && sourceName.test(tidy(e.innerText)))));
                        // A header that contains only its h3 is one visible title.
                        // Independent titles, even with the same text, stay ambiguous.
                        const headings=titleNodes.filter(e=>!titleNodes.some(n=>n!==e && e.contains(n) &&
                            tidy(e.innerText)===tidy(n.innerText)));
                        if(headings.length>1 && headings.some(e=>sourceName.test(tidy(e.innerText))))result.sourceLayout='multiple_titles';
                        if(headings.length===1 && sourceName.test(tidy(headings[0].innerText))){
                            result.sourceHeading=true;
                            result.sourceLayout='adjacent_title';
                            const kinds=new Set();
                            for(const row of next.querySelectorAll('li,div,p,[role=listitem]')){
                                if(!visible(row) || row.children.length>6 || !(headings[0].compareDocumentPosition(row)&Node.DOCUMENT_POSITION_FOLLOWING))continue;
                                const share=tidy(row.innerText).match(/^(推荐页?|关注页?|个人主页|搜索页?|同城页?|朋友页?|消息页?|其他):?(\d{1,3}(?:\.\d+)?)%$/);
                                if(share && Number(share[2])<=100)kinds.add(share[1].replace(/页$/,''));
                            }
                            if(kinds.size>=2 && !/dou\+|广告|推广|加热|投放|加载|失败|展开|更多|暂无|--/.test(tidy(next.innerText))){
                                result.sourceBreakdown=true;
                                result.sourceLayout='share_rows';
                            }
                        }
                    }
                    const withTables=siblings.filter(e=>e!==group && after(e) && (e.matches('table,[role=table]') || e.querySelector('table,[role=table]')));
                    const block=withTables[0];
                    if(withTables.length===1 && siblings.includes(group) &&
                       Math.abs(siblings.indexOf(block)-siblings.indexOf(group))===1 &&
                       block.innerText.length<=2500 && block.querySelectorAll('*').length<=300){
                        const tables=block.matches('table,[role=table]')?[block]:[...block.querySelectorAll('table,[role=table]')];
                        const table=tables.length===1 && tables[0];
                        const headings=[...block.querySelectorAll('h1,h2,h3,h4,h5,h6,[role=heading]')]
                            .filter(e=>visible(e) && !e.closest('table,[role=table]'));
                        const titles=headings.map(e=>e.innerText);
                        if(table && table.caption && visible(table.caption))titles.push(table.caption.innerText);
                        for(const e of new Set([block,table].filter(Boolean))){
                            if(e.hasAttribute('aria-label'))titles.push(e.getAttribute('aria-label'));
                        }
                        let local=true;
                        for(let e=table;e && e!==root;e=e.parentElement){
                            if(notThisWork.test(e.getAttribute('aria-label')||'')){local=false;break;}
                        }
                        if(table && local && visible(table) && !table.closest('[hidden],[aria-hidden=true],'+foreign) &&
                           !block.querySelector(foreign) && !block.querySelector('section,article,[role=region]') &&
                           headings.length<=1 && table.querySelectorAll(':scope > caption').length<=1 && titles.length &&
                           titles.every(s=>sourceName.test(tidy(s))) &&
                           !otherScope.test(block.innerText) && !notThisWork.test(block.innerText)){
                            flatTable=table;
                        }
                    }
                }
                const sourceTitles=[];
                for(const e of [...root.querySelectorAll('h2,h3,h4,[role=heading],span,div,p')].slice(0,2400)){
                    if(e.textContent.length>20 || !sourceName.test(tidy(e.textContent)) || !visible(e) ||
                       !after(e) || group.contains(e) || e.closest('table,[role=table]'))continue;
                    if(result.sourceLayout==='marker_text')result.sourceLayout='exact_after_tab';
                    if(reveal && !result.sourceRevealed && !result.paidMarker)sourceTitles.push(e);
                    for(let p=e.parentElement,d=0;p && p!==root && d<5;p=p.parentElement,d++){
                        if(!after(p) || p.contains(group) || p.innerText.length>2500 || p.closest(foreign) ||
                           p.querySelector('[data-aweme-id],[data-item-id],[data-work-id],[data-video-id]') ||
                           notThisWork.test(p.innerText+' '+(p.getAttribute('aria-label')||'')) ||
                           p.querySelector('[role=tab],form,[role=dialog],table,[role=table]') || otherScope.test(p.innerText))break;
                        if(/DOU\s*[+＋]/i.test(p.innerText)){sources.add(p);break;}
                    }
                }
                // The source card can be nested after a trend section. Bring
                // its unique heading and the space below it into view once.
                // Scrolling is not evidence of either a count or a zero.
                const titles=sourceTitles.filter(e=>!sourceTitles.some(n=>n!==e && e.contains(n)));
                if(titles.length===1){
                    const title=titles[0];
                    let local=!!(group.compareDocumentPosition(title)&Node.DOCUMENT_POSITION_FOLLOWING) &&
                        sameSection(title,true) && !title.closest(foreign+',button,[role=button],[role=dialog]');
                    for(let n=title;local && n && n!==root && !n.contains(group);n=n.parentElement){
                        const label=n.innerText+' '+(n.getAttribute('aria-label')||'');
                        if(notThisWork.test(label) || otherScope.test(label) || label.length>2500 ||
                           n.querySelector('[data-item-id],[data-aweme-id],[data-work-id],[data-video-id],[role=tab],[role=tabpanel]'))local=false;
                    }
                    if(local && title.getBoundingClientRect().top>innerHeight*0.55){
                        title.scrollIntoView({block:'start',behavior:'instant'});
                        result.sourceRevealed=true;
                    }
                }
                // A separate compact DOU+ card sometimes has no section heading.
                // Read only a single, explicitly labelled play count in this
                // work view. Reject comparators and any neighbouring section
                // that controls another tab, even when the amount looks valid.
                if(!sources.size){
                    const candidates=new Set();
                    for(const e of [...root.querySelectorAll('b,em,span,div,p,section,li')].slice(0,3000)){
                        if(e.textContent.length>96 || !visible(e) || !after(e) || group.contains(e) || e.closest('table,[role=table]') ||
                            !/^dou\+投放/.test(tidy(e.textContent)))continue;
                        const line=tidy(e.innerText);
                        if(!/^dou\+投放:?(?:(?:带来|贡献|新增|获得)?[\d,]+次播放(?:量)?|播放(?:量|次数):?[\d,]+次?)$/.test(line))continue;
                        let safe=true;
                        for(let p=e;p && p!==root && !p.contains(group);p=p.parentElement){
                            if(!after(p) || otherScope.test(p.innerText+' '+(p.getAttribute('aria-label')||'')) ||
                               p.matches('[role=dialog],[aria-hidden=true],[hidden],header,footer,'+foreign) ||
                               p.querySelector('[role=tab],form,button,a,input,textarea,[role=button]') ||
                               /推荐作品|其他视频|累计消费|订单金额|广告花费|单次成本/.test(p.innerText)){
                                safe=false;break;
                            }
                        }
                        if(safe)candidates.add(e);
                    }
                    const leaves=[...candidates].filter(e=>![...candidates].some(child=>child!==e && e.contains(child)));
                    if(flatTable && leaves.length)flatTable=null;
                    else if(leaves.length===1 && sameSection(leaves[0]) && !/dou\+/i.test(tidy(group.innerText))){
                        result.cards.push(['DOU+投放',leaves[0].innerText]);
                        result.paidRow=true;
                    }
                }
                // Only an explicit extra-traffic row inside a second source
                // heading can stand on its own beyond a dated trend chart.
                // No text or number from the chart is sent to the parser.
                let boundary='nested_boundary';
                const nestedSection=(inner,boxes)=>{
                    const outside=boxes.find(p=>boxes.every(n=>p.contains(n)));
                    const explicit=outside && outside!==inner && root.innerText.length<=60000 &&
                        (surface.match(/dou\+/g)||[]).length===1 &&
                        /^(?:流量来源|播放来源|来源分布)/.test(tidy(outside.innerText)) &&
                        /^额外流量:?dou\+投放/.test(tidy(inner.innerText));
                    const cross='[data-item-id],[data-aweme-id],[data-work-id],[data-video-id],[role=tabpanel]';
                    const unrelated=/相似作品|其他作品|其他视频|同类作品|其他账号|作品对比|作品排行|作品列表|推荐作品|热门作品|对标|投放建议|订单金额|广告花费/;
                    let branch=inner;
                    while(branch && branch!==root){
                        const label=branch.innerText+' '+(branch.getAttribute('aria-label')||'');
                        if(branch.matches(cross) || branch.querySelector(cross) || unrelated.test(label) ||
                           notThisWork.test(label) || otherScope.test(label)){
                            boundary='nested_scope';return false;
                        }
                        if(branch.parentElement.contains(group))break;
                        branch=branch.parentElement;
                    }
                    if(sameSection(inner,true))return true;
                    if(!explicit || !branch || branch===root)return false;
                    const owner=branch.parentElement;
                    if(!owner || owner.children.length>48)return false;
                    const all=[...owner.children];
                    const a=all.findIndex(n=>n.contains(group)),b=all.indexOf(branch);
                    if(a<0 || b<=a)return false;
                    const trend=/^(?:(?:作品|视频)?播放(?:量|时长)?(?:趋势|分析|变化|走势)|流量趋势|完播率趋势|观看趋势|(?:观众|用户)?留存(?:率|分析|趋势)?|观众留存率分析)$/;
                    const title='h1,h2,h3,h4,h5,h6,[role=heading]';
                    for(const n of all.slice(a+1,b)){
                        if(!visible(n) && getComputedStyle(n).display!=='contents')continue;
                        const t=n.innerText+' '+(n.getAttribute('aria-label')||'');
                        if(n.matches(cross) || n.querySelector(cross) || unrelated.test(t) ||
                           n.matches('a,aside,nav,form,[role=tab]') || (n.innerText||'').length>2500){
                            boundary='nested_scope';return false;
                        }
                        const heads=[n,...n.querySelectorAll(title)].filter(v=>v.matches(title) && visible(v));
                        const chart=[...n.querySelectorAll('canvas,svg,[role=img]')].some(visible);
                        if(!heads.length && !n.matches('[role=tab]') && !n.querySelector('[role=tab]') &&
                           !notThisWork.test(t) && !otherScope.test(t))continue;
                        if(chart && !heads.length){
                            const label=[...n.querySelectorAll('span,div,p,b,strong')].find(q=>
                                !q.children.length && visible(q) && trend.test(tidy(q.innerText)));
                            if(label && tidy(n.innerText).startsWith(tidy(label.innerText)))heads.push(label);
                        }
                        if(!chart || heads.length!==1 || !trend.test(tidy(heads[0].innerText))){
                            boundary=chart?'nested_chart':'nested_heading';return false;
                        }
                        if([...n.querySelectorAll('[role=tab]')].filter(visible).some(q=>
                           !/^(?:近\d+[天日]|过去\d+[天日]|今日|昨日|累计|实时|发布以来|播放量|完播率|平均播放时长|按[时天日])$/.test(tidy(q.innerText)))){
                            boundary='nested_tab';return false;
                        }
                    }
                    return true;
                };
                // When "extra traffic" is inside "traffic sources" both
                // headings can point at the same promotion row. Keep only
                // the innermost region if every candidate contains it and
                // sees precisely that one marker. Never merge siblings.
                if(sources.size>1 && !flatTable){
                    const boxes=[...sources];
                    const inner=boxes.find(n=>boxes.every(p=>p.contains(n)));
                    // A chart or tooltip in the enclosing panel is not
                    // part of the amount. Inspect just the one visible
                    // paid row under the inner source heading. An extra
                    // marker in any enclosing panel remains a conflict.
                    const single=inner && boxes.every(n=>(tidy(n.innerText).match(/dou\+/g)||[]).length===1);
                    let why=!inner?'separate':!single?'nested_duplicate':
                        !nestedSection(inner,boxes)?boundary:'';
                    if(!why){
                        const reject='[hidden],[aria-hidden=true],[inert],[data-state=inactive],table,[role=table],'+
                                     'form,[role=tabpanel],aside,nav,button,[role=button],a,input,textarea,dialog';
                        const forbidden=/相似作品|其他账号|投放建议|单次成本|订单金额|广告花费/;
                        const rowSet=new Set();
                        for(const n of [inner,...inner.querySelectorAll('li,div,p,dd,dl,span,section,[role=listitem]')].slice(0,300)){
                            if(!visible(n) || n.closest(reject) || n.innerText.length>120 ||
                               n.querySelector('a,button,input,form,textarea,[role=button],[data-aweme-id],[data-work-id],[data-video-id],[data-item-id]') ||
                               [...n.querySelectorAll(reject)].some(q=>/dou\+|\d|次播放/.test(tidy(q.textContent))))continue;
                            const raw=n.innerText.normalize('NFKC').trim();
                            if(/[\d,]\s+[\d,]/.test(raw))continue;
                            const row=tidy(raw).replace(/^(?:额外流量|流量来源):?/,'');
                            const match=row.match(/^dou\+(?:投放)?:?(?:带来|贡献|新增|获得)?(0|[1-9]\d{0,14}|[1-9]\d{0,2}(?:,\d{3}){1,4})次播放(?:量)?$/);
                            if(match)rowSet.add(match[1]);
                        }
                        if(forbidden.test(inner.innerText) || rowSet.size>1)why='nested_conflict';
                        else if(rowSet.size===1){
                            result.cards.push(['DOU+投放','DOU+投放'+[...rowSet][0]+'次播放']);
                            result.paidRow=true;
                            result.sourceHeading=true;
                            result.paidBinding='nested_row';
                        }else if(!sameSection(inner) || /\d[ \t\u00a0]+\d/.test(inner.innerText) ||
                            inner.querySelector('table,[role=table],form,[role=tabpanel],aside,nav') ||
                            [...inner.querySelectorAll('[hidden],[aria-hidden=true],[inert],[data-state=inactive]')].some(v=>tidy(v.textContent)))
                            why='nested_layout';
                        else{
                            sources.clear();
                            sources.add(inner);
                            result.sourceHeading=true;
                            result.paidBinding='nested';
                        }
                    }
                    if(why)result.paidBinding=why;
                }
                if(flatTable && sources.size)flatTable=null;
                else if(sources.size===1 && sameSection([...sources][0])){
                    const source=[...sources][0];
                    flat.push(source);
                    // Some source lists label the row "DOU+" without 投放.
                    // Only an exact local row with a play unit can qualify.
                    if((tidy(source.innerText).match(/dou\+/g)||[]).length===1 &&
                       !source.closest(foreign) && !source.querySelector(foreign+',button,[role=button]') &&
                       !notThisWork.test(source.innerText+' '+(source.getAttribute('aria-label')||''))){
                        for(const row of source.querySelectorAll('li,div,p,[role=listitem]')){
                            if(!visible(row) || row.innerText.length>80 || row.querySelector('[hidden],[aria-hidden=true]'))continue;
                            const match=row.innerText.normalize('NFKC').trim().match(
                                /^DOU\s*\+\s*:?\s*(?:(\d{1,15}|\d{1,3}(?:,\d{3}){1,4})\s*次\s*播放(?:量)?|播放(?:量|次数)\s*:?\s*(\d{1,15}|\d{1,3}(?:,\d{3}){1,4})\s*次?)$/i);
                            if(match){
                                result.cards.push(['DOU+投放','DOU+投放'+(match[1]||match[2])+'次播放']);
                                result.paidRow=true;
                                break;
                            }
                        }
                    }
                }
                // Some traffic widgets put the promotion label and its value
                // in a definition list, or beside a sibling help button. Bind
                // the smallest non-interactive row, never the whole view.
                if(!sources.size && !flatTable && !result.paidRow && result.paidMarker){
                    const labels=hits.filter(([,name])=>name.startsWith('dou+'));
                    const leaves=labels.filter(([e])=>!labels.some(([n])=>n!==e && e.contains(n)));
                    result.paidBinding=!leaves.length?'marker':leaves.length!==1 ||
                        root.innerText.length>60000 || (surface.match(/dou\+/g)||[]).length!==1?'ambiguous':'scope';
                    if(result.paidBinding==='scope'){
                        const [label,name]=leaves[0];
                        let safe=after(label) && !group.contains(label) && sameSection(label) && !label.closest(
                            foreign+',header,footer,table,[role=table],button,[role=button],[role=dialog]');
                        for(let n=label;safe && n && n!==root && !n.contains(group);n=n.parentElement){
                            const context=n.innerText+' '+(n.getAttribute('aria-label')||'');
                            if(!after(n) || !visible(n) || otherScope.test(context) || notThisWork.test(context) ||
                               n.querySelector('[role=tab],[role=tabpanel],[data-aweme-id],[data-item-id],[data-work-id],[data-video-id]') ||
                               /累计消费|订单金额|广告花费|单次成本|相似作品|示例|投放建议/.test(context))safe=false;
                        }
                        if(!safe)result.paidBinding=!after(label)?'position':'boundary';
                        if(safe){
                            result.paidBinding='unit';
                            result.paidRow=true;
                            const blocked=foreign+',button,input,textarea,[role=button],table,[role=table],[hidden],[aria-hidden=true],[role=dialog],'+
                                'section,article,li,[role=listitem],[role=row],header,footer';
                            for(let n=label.parentElement,depth=0;n && n!==root && !n.contains(group) && depth<5;n=n.parentElement,depth++){
                                const line=n.innerText.normalize('NFKC').trim();
                                if(line.length>120 || n.querySelector(blocked) || n.querySelectorAll('*').length>30)break;
                                if(!/\d/.test(line))continue;
                                // A malformed thousands separator must not
                                // turn into an integer during card compaction.
                                if(/\d\s+\d/.test(line))break;
                                const row=tidy(line).replace(/^额外流量:?/,'');
                                const value=row.startsWith(name)?row.slice(name.length).replace(/^:/,''):
                                    row.endsWith(name)?row.slice(0,-name.length):'';
                                if(name==='dou+投放' ?
                                   !/^(?:(?:带来|贡献|新增|获得)?[\d,]+次播放(?:量)?|播放(?:量|次数):?[\d,]+次?)$/.test(value):
                                   !/^[\d,]+(?:次(?:播放(?:量)?)?)?$/.test(value))continue;
                                result.cards.push([name,row]);
                                result.paidBinding='paired';
                                break;
                            }
                        }
                    }
                }
                if(result.paidMarker && !result.paidBinding){
                    result.paidBinding=flatTable?'table':flat.length>1?'source':result.paidRow?'row':'other_section';
                }
                result.flatTraffic=true;
                result.activePane=true;
                result.sourceVisible=flat.length>1 || !!result.sourceBreakdown || !!(result.sourceHeading && result.paidRow);
                result.panel=flat.map(e=>e.innerText).join('\n');
                result.labels=[...new Set(hits.filter(([e])=>flat.some(p=>p.contains(e))).map(([,k])=>k))];
            }
        }
    }
    if(activePane){
        result.activePane=true;
        result.sourceVisible=adjacentSource;
        if(adjacentSource)result.adjacentSource=true;
        if(paneId)result.paneId=paneId;
        if(paneLabel)result.paneLabel=paneLabel;
    }
    if(activePane || flatTable){
        // Counts without a unit are admissible only at the intersection
        // of one paid row and one explicit play-count column.
        const tables=flatTable?[flatTable]:[...root.querySelectorAll('table,[role=table]')].filter(visible).slice(0,8);
        for(const table of tables){
            if(!flatTable){
                const scope=table.closest('section,article,[role=region],[role=tabpanel]')||root;
                const context=scope.innerText+' '+(scope.getAttribute('aria-label')||'');
                if(!root.contains(scope) || !/(?:流量来源|额外流量|来源分布|播放来源)/.test(context) ||
                    otherScope.test(context))continue;
            }
            const rows=[...table.querySelectorAll('tr,[role=row]')].filter(visible);
            if(!rows.length || rows.length>100 || table.querySelector('table,[role=table]'))continue;
            if(flatTable && (table.querySelector('[aria-colindex],[aria-rowindex],[aria-colspan],[aria-rowspan],[colspan],[rowspan]') ||
                rows.some((r,i)=>[...r.children].some(c=>!visible(c) ||
                    !(c.matches('th,td') ? c.colSpan===1 && c.rowSpan===1 :
                      table.matches('[role=table]') && r.matches('[role=row]') &&
                      c.matches(i?'[role=cell],[role=rowheader]':'[role=columnheader]'))))))continue;
            const cells=row=>[...row.children].filter(visible);
            const heads=cells(rows[0]);
            if(!heads.length || heads.some(e=>!e.matches('th,[role=columnheader]')))continue;
            if(flatTable && rows.some(r=>r.children.length!==heads.length))continue;
            const column=re=>heads.map((h,i)=>re.test(tidy(h.innerText))?i:-1).filter(i=>i>=0);
            const sources=column(/^(流量)?来源(?:类型)?$/), plays=column(/^播放(?:量|次数)(?:\(次\))?$/);
            if(sources.length!==1)continue;
            result.sourceVisible=true;
            if(plays.length===1)result.playColumn=true;
            const paid=rows.slice(1).map(cells).filter(row=>row.length===heads.length &&
                row.every(e=>!e.matches('[colspan],[rowspan]')) && /^dou\+(投放)?$/.test(tidy(row[sources[0]].innerText)));
            if(paid.length!==1 || heads.some(e=>e.matches('[colspan],[rowspan]')))continue;
            result.paidRow=true;
            const shares=column(/^(?:流量|播放|来源)?占比(?:\(%\))?$/);
            if(shares.length===1){
                const share=tidy(paid[0][shares[0]].innerText);
                if(/^\d{1,3}(?:\.\d+)?%$/.test(share) && Number(share.slice(0,-1))<=100)result.paidShare=true;
            }
            if(plays.length!==1)continue;
            const count=paid[0][plays[0]].innerText.normalize('NFKC').trim()
                .match(/^(\d{1,15}|\d{1,3}(?:,\d{3}){1,4})(?:\s*次)?$/);
            if(count){
                result.cards.push(['DOU+投放','DOU+投放'+count[1]+'次播放']);
            }
        }
    }
    if(home){
        // Bind the switch to its own account summary. Do not borrow the
        // "近7天" selector of a chart, a trending video or a hidden tab.
        const candidates=new Map();
        result.scoped=dates.length>0;
        result.markers=dates.length;
        result.periods=new Set(dates.map(([,m])=>m)).size;
        const leafDates=dates.filter(([e,m])=>!dates.some(([v,n])=>m===n && e!==v && e.contains(v)));
        result.distinctNodes=leafDates.length;
        const marker=dates[0]?.[1]||'';
        result.periodKind=result.periods>1?'mixed':rolling.test(marker)?'rolling':range.test(marker)?'range':
            ['昨日','昨天','今日','本周','上周','近30天','过去30天'].includes(marker)?marker:'other';
        const groupSelector='[role=tablist],[role=radiogroup],[role=group]';
        const optionSelector='[role=tab],[role=radio],button,[aria-selected],[aria-checked],[aria-pressed],[data-state]';
        const on='[aria-selected=true],[aria-checked=true],[aria-pressed=true],[data-state=active],[data-state=checked]';
        const off='[aria-selected=false],[aria-checked=false],[aria-pressed=false],[data-state=inactive],[data-state=unchecked]';
        const option=e=>e.closest(optionSelector)||e;
        const accountBox=p=>{
            const lines=p.innerText.split('\n').map(tidy);
            if(lines.some(s=>/热门作品|作品排行|热门视频|单条作品数据|趋势图|作品趋势|视频趋势|数据趋势|同类作品|同行对比|账号对比|行业均值/.test(s)))return false;
            return hits.some(([e,k])=>p.contains(e) && /^(?:主页访问|净增粉丝)/.test(k)) ||
                lines.some(s=>heading.test(s) || (markOf(s) && !period.test(s) && !range.test(s)));
        };
        for(const [el,mark] of dates){
            const control=option(el);
            if(control.closest(off))continue;
            const selected=control.matches(on);
            const list=control.matches(optionSelector)?control.closest(groupSelector):null;
            if(list && (!selected || [...list.querySelectorAll(on)].filter(visible).length!==1))continue;
            const sibling=e=>selected && list && option(e).closest(groupSelector)===list &&
                option(e).matches(off) && !option(e).matches(on);
            if(mark==='上周' || mark==='昨日' || (rolling.test(mark) && control.hasAttribute('aria-controls'))){
                const id=control.getAttribute('aria-controls');
                if(!selected || !list || (!rolling.test(mark) &&
                        (!control.matches('[role=tab][aria-selected=true]') || !list.matches('[role=tablist]'))) ||
                    !id || !/^[A-Za-z0-9_:-]{1,100}$/.test(id))continue;
                const panes=root.querySelectorAll('[id="'+id+'"]');
                if(panes.length!==1 || !panes[0].matches('[role=tabpanel]') || !visible(panes[0]))continue;
                if(!accountBox(panes[0]))continue;
                if(panes[0].innerText.length<=6500)candidates.set(panes[0],{period:mark,selected:true});
                continue;
            }
            const boundary=el.closest('section,article,[role=tabpanel],[role=region]')||root;
            for(let p=el.parentElement,depth=0; p && boundary.contains(p) && depth<7; p=p.parentElement,depth++){
                const names=hits.filter(([e])=>p.contains(e) &&
                    (e.closest('section,article,[role=tabpanel],[role=region]')||root)===boundary).map(h=>h[1]);
                if(!names.some(k=>/^(作品|视频)?播放(量|次数)$/.test(k)) ||
                   !names.some(k=>/^(主页访问|净增粉丝|作品点赞|作品分享|作品评论)/.test(k)))continue;
                if(p===document.body || p.innerText.length>6500)break;
                if(!accountBox(p))continue;
                if(dates.some(([e,m])=>m!==mark && p.contains(e) &&
                        !sibling(e)))break;
                const existing=candidates.get(p);
                if(existing && existing.period!==mark)return result;
                const excluded=dates.filter(([e])=>p.contains(e) && sibling(e)).map(([,m])=>m);
                // Inline buttons are often one innerText line. Only replace a
                // run made entirely of options from this verified switch.
                const groupText=selected && list && p.contains(list)?tidy(list.innerText):'';
                const run=groupText && groupText.length<=100 && [...list.querySelectorAll(optionSelector)]
                    .filter(e=>visible(e) && (e===control || sibling(e)) && period.test(tidy(e.innerText)))
                    .map(e=>tidy(e.innerText)).join('')===groupText?groupText:'';
                candidates.set(p,{period:mark,selected:selected||!!existing?.selected,excluded,run});
                break;
            }
        }
        // Some versions render the period in an outer header and every
        // number in its own article. Others repeat the same period per
        // group. Require one explicit account summary, never the full page.
        if(!candidates.size && result.periods===1 && (rolling.test(marker)||range.test(marker))){
            const panelSelector='section,article,[role=region],[role=tabpanel]';
            const labelSelector='h1,h2,h3,h4,h5,h6,[role=heading]';
            const uniqueTitle=p=>{
                const names=[...p.querySelectorAll(labelSelector+',div,span,p,strong')].filter(e=>
                    e.textContent.length<=30 && heading.test(tidy(e.textContent)) && visible(e));
                const leaves=names.filter(e=>!names.some(n=>e!==n && e.contains(n)));
                const explicit=tidy(p.getAttribute('aria-label')||'');
                return leaves.length===1 || (!leaves.length && heading.test(explicit));
            };
            const checked=new Set();
            for(const [date] of leafDates){
                for(let p=date.parentElement,n=0;p && p!==root && n<12;p=p.parentElement,n++){
                    if(checked.has(p))break;
                    checked.add(p);
                    if(p.innerText.length>6500 || p.querySelectorAll('*').length>1100)break;
                    const fields=hits.filter(([e])=>p.contains(e));
                    if(!fields.some(([,k])=>/^(作品|视频)?播放(量|次数)$/.test(k)) ||
                       !fields.some(([,k])=>/^(主页访问|净增粉丝)/.test(k)))continue;
                    const markers=leafDates.filter(([e])=>p.contains(e));
                    if(!accountBox(p) || !uniqueTitle(p) || markers.some(([e])=>
                        option(e).closest(off) || (option(e).matches(optionSelector) &&
                        option(e).closest(groupSelector) && !option(e).matches(on))))continue;
                    const boundary=e=>{
                        const box=e.closest(panelSelector);
                        return box && p.contains(box)?box:p;
                    };
                    const scopes=new Set(fields.map(([e])=>boundary(e)));
                    // A marker inside one unrelated panel cannot date a
                    // sibling. Either the header dates the whole group or
                    // each metric panel carries exactly that same period.
                    const shared=markers.some(([e])=>boundary(e)===p && !e.closest('figure,[role=img]'));
                    if(!shared && [...scopes].some(area=>area===p || !markers.some(([e])=>boundary(e)===area)))continue;
                    if([...scopes].some(area=>area!==p && (area.matches('[role=tabpanel]') ||
                            [...area.querySelectorAll(labelSelector)].some(h=>{
                                const title=tidy(h.innerText);
                                return !names.has(title) && !heading.test(title) && markOf(title)!==marker;
                            }))))continue;
                    candidates.set(p,{period:marker,selected:false,grouped:true});
                    break;
                }
            }
        }
        // A compact homepage can group account cards below two period
        // headers without a separate account heading. Require the account
        // metrics themselves and several explicit seven-day comparisons.
        const series=[/^(?:作品|视频)?播放(?:量|次数)$/, /^主页访问(?:量|次数)$/,
            /^净增粉丝(?:量|数)?$/, /^(?:作品点赞|点赞量|点赞数|获赞数)$/,
            /^(?:作品评论|评论数|评论量)$/, /^(?:作品分享|分享量|分享数|分享次数)$/];
        const primary=hits.filter(([e,k])=>!hits.some(([child,key])=>key===k && child!==e && e.contains(child)))
            .map(([e,k])=>[e,series.findIndex(rx=>rx.test(k))]).filter(([,index])=>index>=0);
        result.summaryMask=primary.reduce((mask,[,i])=>mask|(1<<i),0);
        result.compared=0;
        if(!candidates.size && rolling.test(marker) && result.periods===1 &&
                (result.summaryMask & 7)===7 && leafDates.length<=8){
            const danger=/热门|排行榜?|趋势|同行|同类|对标|行业|竞品|作品列表|单条作品|累计|全部时间|全部时期|历史总计|视频详情|粉丝画像|内容分析/;
            const unrelated='figure,[role=img],canvas,svg,table,[role=table],[role=tabpanel]';
            const visited=new Set();
            for(const [date] of leafDates){
                for(let p=date.parentElement,depth=0;p && p!==root && depth<12;p=p.parentElement,depth++){
                    if(visited.has(p))break;
                    visited.add(p);
                    const rows=primary.filter(([e])=>p.contains(e));
                    if(rows.length<5)continue;
                    if(rows.length>6 || new Set(rows.map(([,i])=>i)).size!==rows.length)break;
                    if(![0,1,2].every(i=>rows.some(([,index])=>i===index)))continue;
                    if(p.innerText.length>4000 || p.querySelectorAll('*').length>700)break;
                    const body=tidy(p.innerText);
                    if(danger.test(body) || /昨日|今日|昨天|上周|本周|近30[天日]|过去30[天日]/.test(body)
                            || p.querySelector('canvas,figure,[role=tabpanel],table,[role=table]'))break;
                    const local=leafDates.filter(([e])=>p.contains(e));
                    const group=e=>{
                        let branch=e;
                        while(branch.parentElement && branch.parentElement!==p)branch=branch.parentElement;
                        return branch;
                    };
                    const blocks=new Set();
                    let common=false;
                    if(local.some(([e])=>{
                        const t=option(e), region=group(e);
                        if(e.closest(unrelated) || t.closest(off) || t.hasAttribute('aria-controls') ||
                           (t.closest(groupSelector) && t.matches(optionSelector) && !t.matches(on)))return true;
                        if(region.matches('header,[role=heading]'))common=true;
                        else if(rows.some(([node])=>region.contains(node)))blocks.add(region);
                        else return true;
                        return false;
                    }))continue;
                    // Every output card needs a date in its own group or
                    // a shared heading. Never borrow a sibling's date.
                    if(!common && hits.some(([e])=>p.contains(e) && !blocks.has(group(e))))continue;
                    let compared=0;
                    for(const [label] of rows){
                        for(let c=label,d=0;c && c!==p && d<7;c=c.parentElement,d++){
                            if(rows.some(([e])=>e!==label && c.contains(e)))break;
                            const v=tidy(c.innerText);
                            if(v.length>140)break;
                            if(/较前7[日天]/.test(v) && /\d/.test(v.split('较前7')[0])){
                                compared++;break;
                            }
                        }
                    }
                    result.compared=Math.max(result.compared,compared);
                    if(compared<3)continue;
                    candidates.set(p,{period:marker,selected:false,grouped:true,comparisonGroup:true});
                    break;
                }
            }
        }
        // A desktop summary may have extra trend widgets and aliases.
        // Use just the individually labelled cards. Neither chart text nor
        // a sibling's date can supply the value of an account metric.
        result.compact=0;
        result.bound=0;
        if(!candidates.size && result.summaryMask===63 && rolling.test(marker) &&
                result.periods===1 && leafDates.length<=8){
            const reject=/热门|排行|趋势|同类|同行|对标|行业|竞品|作品列表|单条作品|累计|全部时间|历史总计|今日|昨日|上周|本周/;
            const regions='section,article,[role=region],[role=tabpanel]';
            const chart='figure,[role=img],svg,table,[role=table],[role=tablist],[role=radiogroup]';
            const compact=new Map(), groups=new Map(), undated=[];
            // A date picker beside an ordinary "more" link is still a
            // heading only when the complete line has a known meaning.
            const headerLine=/^(?:账号数据(?:概览)?|账号概览|数据概览|数据总览|核心数据|数据中心|数据分析)?[:(]?(?:近|最近|过去)7[天日]\)?(?:查看更多|查看详情|数据详情|更多数据|更多|详情|查看全部|进入数据中心)?$/;
            const stops={region:0,scope:0,header:0,noDate:0,conflict:0,repeat:0};
            result.layout=stops;
            const localDates=leafDates.filter(([e])=>!e.closest(chart) && !option(e).closest(off) &&
                !option(e).hasAttribute('aria-controls') && (!option(e).closest(groupSelector) ||
                    !option(e).matches(optionSelector) || option(e).matches(on)));
            stops.eligible=localDates.length;
            let changes=0;
            for(const [e,index] of primary){
                if(e.closest(chart))continue;
                const label=hits.find(([el])=>el===e)[1];
                let card=null,value='',compared=false;
                for(let p=e,d=0;p && p!==root && d<8;p=p.parentElement,d++){
                    if(primary.some(([other])=>e!==other && p.contains(other)))break;
                    const line=tidy(p.innerText||'').replace(marker,'');
                    if(line.length>140 || reject.test(line))break;
                    const head=line.split(/较前7[天日]/)[0];
                    const raw=head.startsWith(label)?head.slice(label.length).replace(/^:/,''):
                        head.endsWith(label)?head.slice(0,-label.length):'';
                    if(!/^[+−-]?\d[\d,]*(?:\.\d+)?(?:次|人|万)?$/.test(raw))continue;
                    card=p;value=line;compared=head!==line;
                    if(compared)break;
                }
                if(!card)continue;
                result.compact++;
                let binding,panel,stop='noDate';
                for(let p=card,d=0;p && p!==root && d<12;p=p.parentElement,d++){
                    const dated=localDates.filter(([el])=>p.contains(el));
                    if(!dated.length){
                        if(p.matches(regions) && !(p.matches('article,section') &&
                            primary.filter(([n])=>p.contains(n)).length===1 &&
                            tidy(p.innerText)===value && !p.hasAttribute('aria-label') &&
                            !p.hasAttribute('aria-labelledby'))){stop='region';break;}
                        continue;
                    }
                    if(p.innerText.length>6500 || reject.test(tidy(p.innerText)) ||
                       reject.test(tidy(p.getAttribute('aria-label')||'')) ||
                       p.querySelector('table,[role=table],[role=tabpanel],figure')){
                        stop='scope';break;
                    }
                    panel=p;
                    stop='header';
                    // The marker's own section must contain the card. For
                    // CSS-only groups require a header or a direct label
                    // preceding the metrics, never a second metric section.
                    binding=dated.find(([el])=>{
                        const area=el.closest(regions);
                        if(area && !area.contains(e))return false;
                        if(card.contains(el))return true;
                        let head=el;
                        while(head.parentElement && head.parentElement!==p)head=head.parentElement;
                        if(primary.some(([n])=>head.contains(n)))return false;
                        return !!(head.compareDocumentPosition(e)&Node.DOCUMENT_POSITION_FOLLOWING) &&
                            (head.matches('header,[role=heading]') || markOf(tidy(head.innerText))===marker ||
                             (dated.length===1 && headerLine.test(tidy(head.innerText)) &&
                              !head.querySelector('input,[role=tabpanel],table,figure')));
                    });
                    break;
                }
                if(!binding){
                    stops[stop]++;
                    if(stop==='region')undated.push({e,index,label,value});
                    continue;
                }
                result.bound++;
                const date=binding[0];
                if(!groups.has(date))groups.set(date,{panel,fields:new Set()});
                const group=groups.get(date);
                if(group.panel!==panel)stops.conflict++;
                group.fields.add(index);
                if(compact.has(index)){
                    // Count mirrored cards once, including their comparison
                    // text. A different alias, count, unit or delta vetoes it.
                    const [prior,shown]=compact.get(index);
                    if(prior!==label || shown!==value)stops.conflict++;
                    else stops.repeat++;
                    continue;
                }
                compact.set(index,[label,value]);
                if(compared)changes++;
            }
            result.compared=Math.max(result.compared,changes);
            // A standalone six-card account section may have a date
            // header immediately above it. Only its own adjacent heading
            // can date the whole section. Do not combine different sections
            // just because their dates or values happen to agree.
            stops.sectionMask=undated.reduce((n,c)=>n|(1<<c.index),0);
            // Desktop creator home puts the time combobox beside the tabs,
            // outside the account panel. Latest work and income are other
            // widgets with the same labels and/or their own rolling period.
            if(!result.bound && undated.length===6 && stops.sectionMask===63){
                const tabSel='[role=tab],.semi-tabs-tab,.ant-tabs-tab';
                const paneSel='[role=tabpanel],.semi-tabs-pane,.ant-tabs-tabpane';
                const selected='[aria-selected=true],.semi-tabs-tab-active,.ant-tabs-tab-active';
                const active=[...root.querySelectorAll(tabSel)].filter(t=>visible(t) &&
                    t.matches(selected) && !t.matches(off) && tidy(t.innerText)==='账号总览');
                stops.overview=active.length;
                const tab=active.length===1 && active[0];
                const bar=tab && tab.closest('[role=tablist],.semi-tabs-bar,.ant-tabs-nav');
                const pane=undated[0].e.closest(paneSel);
                const unique=(id,node)=>!!id && node.id===id && document.querySelectorAll('#'+CSS.escape(id)).length===1;
                stops.bar=Number(!!bar);
                stops.panel=Number(!!pane);
                stops.order=undated.map(c=>c.index).join('');
                stops.common=Number(!!pane && undated.every(c=>pane.contains(c.e)));
                // Retain the explicit date range only if the same data
                // center identifies a single period before the active tab.
                const overview=()=>{
                    const out={...result,bound:6,candidates:1,grouped:true,period:marker,text:marker,
                               selected:false,cards:undated.map(c=>[c.label,c.value])};
                    for(let p=tab.parentElement;p && p!==root;p=p.parentElement){
                        if(!undated.every(c=>p.contains(c.e)))continue;
                        const text=tidy(p.innerText);
                        if(text.length>6500 || /收入变现/.test(text))break;
                        if(!text.includes('统计周期'))continue;
                        const range=text.match(/数据中心统计周期:?(\d{4}\.\d\d\.\d\d)[-~至](\d{4}\.\d\d\.\d\d)\(每天12点更新\)/);
                        if(range && text.indexOf(range[0])<text.indexOf('账号总览') &&
                           text.split('统计周期').length===2 && text.split('账号总览').length===2)
                            out.window=range.slice(1).map(s=>s.replace(/\./g,'-'));
                        break;
                    }
                    return out;
                };
                stops.link=Number(!!tab && tab.hasAttribute('aria-controls'))+
                    2*Number(!!pane && pane.hasAttribute('aria-labelledby'));
                if(bar && pane && visible(pane) && !pane.closest(off) &&
                   [...bar.querySelectorAll(tabSel)].filter(t=>visible(t) && t.matches(selected)).length===1 &&
                   /近期作品|直播数据/.test(tidy(bar.innerText)) &&
                   (!tab.hasAttribute('aria-controls') || unique(tab.getAttribute('aria-controls'),pane)) &&
                   (!pane.hasAttribute('aria-labelledby') || unique(pane.getAttribute('aria-labelledby'),tab)) &&
                   undated.every(c=>c.e.closest(paneSel)===pane) &&
                   primary.filter(([e])=>pane.contains(e)).length===6 &&
                   !reject.test(tidy(pane.innerText)) && !/最新作品|其他账号|近30[日天]/.test(tidy(pane.innerText))){
                    stops.pane=1;
                    for(let node=pane.parentElement,d=0;node && node!==root && d<12;node=node.parentElement,d++){
                        if(!node.contains(bar))continue;
                        if(node.innerText.length>3500 || /收入变现|最新作品|同行对比/.test(tidy(node.innerText)) ||
                           [...node.querySelectorAll(paneSel)].filter(visible).length!==1 ||
                           [...node.querySelectorAll('[role=tablist]')].filter(visible).some(t=>t!==bar) ||
                           (pane.id && [...root.querySelectorAll(tabSel)].some(t=>t!==tab &&
                                t.getAttribute('aria-controls')===pane.id)))break;
                        if(!tab.hasAttribute('aria-controls') && !pane.hasAttribute('aria-labelledby') &&
                           !node.matches('.semi-tabs,.ant-tabs,[data-testid="account-overview"]'))break;
                        const nearby=leafDates.filter(([date])=>node.contains(date));
                        if(!nearby.length)continue;
                        stops.pickers=nearby.length;
                        if(nearby.length!==1)break;
                        const date=nearby[0][0];
                        const combo=date.closest('[role=combobox],.semi-select,.ant-select');
                        if(!combo || !node.contains(combo) || combo.closest('figure,table,[role=img],'+off) ||
                           pane.contains(combo) || !visible(combo) || combo.matches('[aria-expanded=true]') ||
                           !(combo.compareDocumentPosition(pane)&Node.DOCUMENT_POSITION_FOLLOWING))break;
                        const region=combo.closest(regions);
                        if(region && !region.contains(pane))break;
                        let caption=tidy(combo.innerText);
                        if(caption===marker && combo.parentElement && node.contains(combo.parentElement))
                            caption=tidy(combo.parentElement.innerText);
                        if(caption!=='时间'+marker && caption!=='时间:'+marker)break;
                        stops.time=1;
                        return overview();
                    }
                }
                // Some desktop layouts use ordinary sections, or nest the
                // selected panel inside another tab container. Prove the
                // complete visible header and ordered comparison strip in
                // one widget without depending on library-specific classes.
                if(tab){
                    const before=(a,b)=>!!(a.compareDocumentPosition(b)&Node.DOCUMENT_POSITION_FOLLOWING);
                    const first=undated[0].e;
                    const between=leafDates.filter(([el])=>before(tab,el) && before(el,first));
                    stops.between=between.length;
                    let group=first;
                    while(group && !undated.every(c=>group.contains(c.e)))group=group.parentElement;
                    const core=group && group!==root && primary.filter(([e])=>group.contains(e)).length===6;
                    const panels=new Set(undated.map(c=>c.e.closest('[role=tabpanel]')));
                    stops.panels=panels.size;
                    const target=tab.getAttribute('aria-controls');
                    const named=first.closest('[role=tabpanel]');
                    const owner=named?.getAttribute('aria-labelledby');
                    if(core && panels.size===1 && between.length===1 &&
                       !undated.some(c=>c.e.closest(off)) && !group.contains(tab)){
                        const date=between[0][0];
                        let widget=group;
                        while(widget && (!widget.contains(tab) || !widget.contains(date)))widget=widget.parentElement;
                        // Multiple independent tab widgets can reuse generated
                        // IDs. Resolve both references in this component only.
                        const resolve=id=>{
                            if(!id || !widget)return null;
                            const found=widget.querySelectorAll('#'+CSS.escape(id));
                            return found.length===1?found[0]:null;
                        };
                        const controlled=resolve(target), label=resolve(owner);
                        const badOwner=(target && (!controlled || !undated.every(c=>controlled.contains(c.e)))) ||
                            (owner && (!label || !(label===tab || tab.contains(label) || label.contains(tab)))) ||
                            (named && !owner && !target && named.getAttribute('aria-label')!=='账号总览') ||
                            (named?.id && widget && [...widget.querySelectorAll(tabSel)].some(t=>t!==tab &&
                                t.getAttribute('aria-controls')===named.id));
                        stops.ownerConflict=Number(!!badOwner);
                        const region=date.closest(regions);
                        const foreign=region && !region.contains(first) && !region.contains(tab);
                        stops.foreign=Number(!!foreign);
                        if(widget && widget!==root && !foreign && !badOwner && !date.closest('figure,table,[role=img],'+off) &&
                           !date.closest('[aria-expanded=true]') && widget.innerText.length<=6500){
                            const text=tidy(widget.innerText);
                            const header=text.match(/账号总览近期作品直播数据时间:?(?:近|最近|过去)7[天日]/g)||[];
                            const strip=tidy(group.innerText);
                            const compared=(strip.match(/较前7[天日]/g)||[]).length;
                            stops.headers=header.length;
                            stops.comparisons=compared;
                            const order=undated.map(c=>c.label).join('|');
                            const prefix=header.length===1 ? text.split(header[0])[1] : '';
                            const unrelated=/直播筛选|收入变现|其他账号|最新作品|单个作品|单篇|视频详情|近30[天日]|本月|上月/;
                            if(header.length===1 && header[0].endsWith(marker) && prefix.startsWith(undated[0].label) &&
                               order==='播放量|主页访问量|作品点赞|作品分享|作品评论|净增粉丝' &&
                               compared===6 && !reject.test(strip) && !unrelated.test(strip) &&
                               !undated.some(c=>unrelated.test(c.e.closest(regions)?.getAttribute('aria-label')||'')) &&
                               ![...widget.querySelectorAll('[role=tablist]')].some(b=>visible(b) && !b.contains(tab) &&
                                   before(tab,b) && before(b,first))){
                                stops.strip=1;
                                return overview();
                            }
                        }
                    }
                }
            }
            if(!result.bound && undated.length===6 && stops.sectionMask===63 &&
               localDates.length && localDates.length===leafDates.length){
                const first=undated[0].e;
                const outside='figure,table,[role=table],[role=tabpanel],[role=tablist],aside,nav,[role=img]';
                const unrelated=/昨日|昨天|今日|当日|本月|上月|近30[天日]|过去30[天日]|视频详情|其他作品|单篇|单个作品|作品详情/;
                const safe=e=>{
                    const text=tidy(e.innerText||'')+tidy(e.getAttribute('aria-label')||'');
                    return text.length<=2500 && !reject.test(text) && !unrelated.test(text) &&
                        !e.closest(outside) && !e.querySelector(outside);
                };
                stops.section=0;
                for(let box=first.parentElement,depth=0;box && box!==root && depth<15;box=box.parentElement,depth++){
                    if(!undated.every(c=>box.contains(c.e)))continue;
                    if(primary.filter(([e])=>box.contains(e)).length!==6 ||
                       localDates.some(([e])=>box.contains(e)) || !safe(box))break;
                    stops.section=1;
                    const owner=box.parentElement;
                    const head=box.previousElementSibling;
                    if(!owner || owner===root || !head || !visible(head) || !safe(head) ||
                       head.querySelector('input,form,canvas') || hits.some(([e])=>head.contains(e)))continue;
                    if(localDates.filter(([e])=>head.contains(e)).length!==1 ||
                       localDates.filter(([e])=>owner.contains(e)).length!==1 ||
                       primary.some(([e])=>owner.contains(e) && !box.contains(e)))continue;
                    stops.section=2;
                    const caption=tidy(head.innerText||'');
                    if(!headerLine.test(caption) && markOf(caption)!==marker)continue;
                    if(!safe(owner) || owner.querySelectorAll('*').length>800)break;
                    const titles=[...owner.querySelectorAll('h1,h2,h3,h4,h5,h6,[role=heading]')].filter(visible);
                    if(titles.some(h=>!heading.test(tidy(h.innerText)) && !names.has(tidy(h.innerText)) &&
                            !headerLine.test(tidy(h.innerText))))break;
                    stops.section=3;
                    return {...result,bound:6,candidates:1,grouped:true,period:marker,text:marker,
                            selected:false,cards:undated.map(c=>[c.label,c.value])};
                }
            }
            // Never join independent dashboards. Duplicate series are
            // admissible only in two neighbouring subsets of one summary,
            // with explicit local dates and a unique combined set of values.
            const [a,b]=[...groups.values()];
            const mirrored=stops.repeat>0 && groups.size===2 && leafDates.length===2 &&
                result.bound===primary.length && result.bound<=12 &&
                a.panel!==b.panel && a.panel.parentElement===b.panel.parentElement &&
                a.panel.parentElement!==root && (a.panel.nextElementSibling===b.panel || b.panel.nextElementSibling===a.panel) &&
                a.fields.size>=2 && b.fields.size>=2 && (a.fields.size<6 || b.fields.size<6) &&
                [a,b].some(g=>g.fields.has(0) && (g.fields.has(1)||g.fields.has(2)));
            if(!stops.conflict && compact.size===6 &&
               (mirrored || (!stops.repeat && (changes>=3 || groups.size>=2)))){
                return {...result,candidates:1,grouped:true,period:marker,text:marker,
                        selected:false,cards:[...compact.values()]};
            }
        }
        result.candidates=candidates.size;
        if(candidates.size!==1)return result;
        const [[el,choice]]=[...candidates];
        box=el;
        const text=box.innerText.split('\n').map(line=>
            choice.run && tidy(line)===choice.run?choice.period:line).filter(line=>{
            const v=tidy(line);
            return !choice.selected || !period.test(v) || v===choice.period ||
                   !(choice.excluded||[]).includes(v);
        }).map(line=>rolling.test(choice.period) && markOf(tidy(line))===choice.period ?
            choice.period : line).join('\n');
        result={...result,...choice,text};
    }
    const seen=new Set();
    for(const [el,label] of hits){
        if(!box.contains(el) || (flat.length && !flat.some(k=>k.contains(el))))continue;
        for(let p=el,n=0;p && box.contains(p) && n<6;p=p.parentElement,n++){
            if(flat.length && !flat.some(k=>k.contains(p)))break;
            let txt=tidy(p.innerText||'');
            if(home && result.period && rolling.test(result.period)){
                txt=txt.replace(result.period,'');
            }
            if(txt.length>120)break;
            if(!txt || txt===label || !/\d/.test(txt.replace(label,'')))continue;
            if(hits.some(([other,k])=>other!==el && label!==k && !el.contains(other) &&
                         !other.contains(el) && p.contains(other)))break;
            const key=label+'|'+txt;
            if(!seen.has(key)){
                result.cards.push([label,txt]);
                seen.add(key);
            }
        }
    }
    return result;
}"""


def _merge_detail(previous,fields):
    merged={**previous,**fields}
    if fields.get("dou_plus_status")=="conflict":
        merged.pop("dou_plus_cached",None)
        # Retain the old observation for audit without presenting it as
        # current when the new page has incompatible counts.
        if "dou_plus" in merged:
            merged["previous_dou_plus"]=merged.pop("dou_plus")
    elif "dou_plus" in merged:
        if "dou_plus" in fields:
            merged.pop("dou_plus_cached",None)
        elif fields.get("dou_plus_status"):
            # A fresh quality reading does not refresh a prior paid count.
            merged["dou_plus_cached"]=True
        merged.pop("dou_plus_status",None)
        merged.pop("previous_dou_plus",None)
    return merged


def _paid_status(phase,observed,conflicts):
    if "dou_plus" in conflicts:
        return "conflict"
    if phase in ("tab_unverified","tab_missing"):
        return "no_tab"
    if phase=="load_error":
        return "unavailable"
    if "paid_in_panel" in observed:
        return "unparsed"
    return "no_label" if "source_panel" in observed else "unconfirmed"


def _accumulate(data,sample,conflicts):
    """Missing fields on a later render do not erase earlier evidence."""
    for key in TRAFFIC:
        if key in conflicts:
            data.pop(key,None)
            continue
        if key not in sample:
            continue
        if key in data and data[key]!=sample[key]:
            conflicts.add(key)
            data.pop(key)
        else:
            data[key]=sample[key]


def matches(text,number):
    # A line break or a copy button may separate the label and full handle.
    # Never accept a prefix, display name, or a partially masked second label.
    text=text.replace("\u200b","").replace("\ufeff","")
    labels=re.findall(r"(?m)^[ \t\u00a0]*抖音号",text)
    values=re.findall(r"(?m)^[ \t\u00a0]*抖音号\s*[:：]?\s*([A-Za-z0-9_.-]+)"
                      r"(?:[ \t\u00a0]*[|｜]?[ \t\u00a0]*复制(?:号码)?)?[ \t\u00a0]*$",text)
    return bool(number and values and len(values)==len(labels) and set(values)=={number})


def _ids(account):
    return tuple(str(getattr(account,key,"") or "").strip() for key in ("douyin_id","uid","sec_uid"))


def _self_match(user,expected):
    number,uid,sec_uid=expected
    handle=str(user.get("unique_id") or user.get("short_id") or "").strip()
    if handle and handle!="0" and number and handle!=number:
        return False
    comparable=[]
    for name,value in (("uid",uid),("sec_uid",sec_uid)):
        actual=str(user.get(name) or "").strip()
        if value not in ("","0") and actual not in ("","0"):
            comparable.append(actual==value)
    return all(comparable) if comparable else None


def _self_response(response,page):
    # Only a self response made by this creator page may stand in for a
    # missing handle. A public profile, a main-site session or an iframe cannot.
    url=urlsplit(response.url)
    return (url.scheme=="https" and url.netloc=="creator.douyin.com"
            and url.path.rstrip("/")=="/aweme/v1/web/user/profile/self"
            and response.request.frame==page.main_frame)


def _page_state(url,path,shell,status=200):
    current=urlsplit(url)
    if status in (403,429,461,471):
        return "limited"
    if re.search(r"安全验证|请完成验证|人机验证|滑块验证",shell) or re.search("/(?:captcha|verifycenter)(?:/|$)",current.path):
        return "verification"
    if re.search("访问过于频繁|访问频繁|操作频繁",shell):
        return "limited"
    if status==401 or re.search("请先登录|验证码登录|扫码登录|登录后使用",shell) or re.search("/login(?:/|$)",current.path):
        return "login"
    if current.scheme!="https" or current.netloc!="creator.douyin.com" or current.path.rstrip("/")!=path.split("?",1)[0]:
        return "redirect"
    return "" if status==200 else "unavailable"


def _preset(first,last,today):
    monday=today-timedelta(days=today.weekday())
    if (first,last)==((monday-timedelta(days=7)).isoformat(),(monday-timedelta(days=1)).isoformat()):
        return "上周"
    if first==last==(today-timedelta(days=1)).isoformat():
        return "昨日"
    return ""


_MAX_DEFERRALS=8
_GUARDS={"cooldown","probe_gap","network_backoff"}
_PACING={"kind_gap","operation_pacing"}


def _deferred(decision):
    from .xhs_auto_notifications import pacing_delay
    signal=getattr(decision,"signal",None)
    if signal=="manual_review_required":
        return {"state":"verification"}
    until=getattr(decision,"next_allowed_at",None)
    if signal in _GUARDS and isinstance(until,datetime):
        if until.tzinfo is None:
            until=until.replace(tzinfo=timezone.utc)
        due=int(until.timestamp())+1
        if time.time()<due<time.time()+86400:
            return {"state":"guarded","signal":signal,"retry_at":due}
    delay=pacing_delay(decision)
    if signal in _PACING and delay:
        return {"state":"pacing","signal":signal,"after":delay}
    return {"state":"guarded"}


def _next_attempt(payload,result,previous,now):
    """Persist the native deadline without sleeping in the single report worker."""
    state=result.get("state")
    signal=result.get("signal")
    # Only a typed read timeout is resumable. A challenge, account change
    # or unidentified exception never gets treated as a transient timeout.
    count=previous.get("timeouts",0)
    if type(count) is not int or count<0:
        count=0
    if state=="interrupted" and signal=="bridge_timeout":
        if count==0:
            payload.update(signal=signal,timeouts=1,retry_at=now+600)
        return
    if state=="interrupted" and signal=="detail_timeout":
        if count<2:
            payload.update(signal=signal,timeouts=count+1,retry_at=now+(300,900)[count])
        return
    if count and state in ("pacing","guarded"):
        payload["timeouts"]=count
    delay=result.get("after")
    due=result.get("retry_at")
    if state=="pacing" and type(delay) is int and 0<delay<86400:
        due=now+delay
    elif state!="guarded" or type(due) is not int or not now<due<now+86400:
        return
    if signal in _GUARDS|_PACING:
        payload["signal"]=signal
    elif "retry_at" in previous:
        # An old bridge can suggest one deadline without a typed reason.
        return
    attempts=previous.get("deferrals",0)
    until=previous.get("expires",now+86400)
    if type(attempts) is not int or type(until) is not int or until<=now:
        attempts,until=0,now+86400
    if attempts>=_MAX_DEFERRALS or due>=until:
        payload["state"]="paused"
        return
    # Keep a first ordinary interval short. Spread only repeated local pacing
    # checks. Never shorten a platform recovery or network deadline.
    if state=="pacing":
        due=max(due,now+min(900,60*(2**attempts)))
        payload["state"]="waiting"
    if due>=until:
        payload["state"]="paused"
        return
    payload.update(retry_at=due,deferrals=attempts+1,expires=until)


async def read_creator(account_id,body,runtime,get_session,model,leases,kind):
    if not isinstance(body,dict) or not runtime.browser or not runtime.engine:
        return {}
    first,last=body.get("start",""),body.get("last","")
    if any(not isinstance(v,str) or not re.fullmatch(r"\d{4}-\d\d-\d\d",v) for v in (first,last)):
        return {}
    items=body.get("items")
    if not isinstance(items,list) or len(items)>3 or any(not isinstance(v,str) or not re.fullmatch("[0-9]{12,24}",v) for v in items):
        return {}
    with get_session() as db:
        account=db.get(model,account_id)
        if not account or account.platform!="douyin" or account.status!="active":
            return {}
        if not (account.storage_state or getattr(account,"creator_storage_state","")):
            return {"state":"login"}
        expected=_ids(account)
        number=expected[0]
        if not any(v not in ("","0") for v in expected):
            return {"state":"account_missing"}
        revision=account.login_revision
        if body.get("revision")!=revision:
            return {}
        identity=runtime.browser.identity_for(account)

    def unchanged(current):
        return (current and current.platform=="douyin" and current.status=="active"
                and current.login_revision==revision and _ids(current)==expected)

    def allowed():
        return not leases._lease_is_alive(runtime.open_browsers.get(account_id))

    decision=runtime.engine.risk.preflight(account_id,kind)
    if not decision.allowed:
        return _deferred(decision)
    async def collect():
        if not allowed():
            return {},"risk_deferred:manual"
        with get_session() as db:
            if not unchanged(db.get(model,account_id)):
                return {},"risk_deferred:changed"
        page=await runtime.browser.new_page(identity,False)
        profiles=[]
        profile_count=0
        verified_self=False
        def observe(response):
            nonlocal profile_count
            try:
                if _self_response(response,page):
                    profile_count+=1
                    if profile_count<=4:
                        profiles.append(response)
            except Exception:
                # A detached worker/frame provides no evidence of ownership.
                return

        async def check_profile():
            nonlocal verified_self
            if profile_count>4:
                return "interrupted"
            while profiles:
                response=profiles.pop(0)
                if response.status in (403,429,461,471):
                    return "limited"
                if response.status==401:
                    return "login"
                if response.status!=200:
                    continue
                try:
                    from app.platforms.douyin.auth import parse_self_profile_response
                    raw=await asyncio.wait_for(response.body(),timeout=2)
                    if len(raw)>1_000_000:
                        continue
                    user,error=parse_self_profile_response(json.loads(raw))
                except Exception:
                    continue
                if error=="logged_out":
                    return "login"
                if user:
                    matched=_self_match(user,expected)
                    if matched is False:
                        return "identity"
                    if matched:
                        verified_self=True
            return ""

        async def panel(path):
            if not allowed():
                return "","manual"
            shell=await page.locator("body").inner_text(timeout=2000)
            state=_page_state(page.url,path,shell) or await check_profile()
            if state:
                return "",state
            if "抖音号" in shell and not matches(shell,number):
                return "","identity"
            app=page.locator('div[id^="garfish_app_for_creator_mono_pc"]:visible').first
            text=await app.inner_text(timeout=2000) if await app.count() else ""
            if "抖音号" in text and not matches(text,number):
                return "","identity"
            if path==HOME and not (verified_self or matches(shell,number) or matches(text,number)):
                return "","account_missing"
            if not allowed():
                return "","manual"
            # The homepage can live outside the work-detail micro frontend.
            # The date and metric parsers still require exact, unambiguous labels.
            state=_page_state(page.url,path,text)
            if not state and path==HOME and not home(text,first,last) and home(shell,first,last):
                text=shell
            return (text.strip() or shell.strip())[:60000],state

        async def probe(path,traffic=False,*,reveal=False):
            try:
                result=await asyncio.wait_for(page.evaluate(_CARD_PROBE,dict(
                    home=path==HOME,labels=panel_labels(path==HOME),traffic=traffic,reveal=reveal)),timeout=2)
            except Exception:
                return {}
            if not isinstance(result,dict) or not allowed() or _page_state(page.url,path,""):
                return {}
            return result

        async def visible(path,data=None,conflicts=None,observed=None):
            if not allowed():
                return "","manual"
            response=await page.goto(ORIGIN+path,wait_until="domcontentloaded",timeout=9000)
            if not response:
                return "","unavailable"
            state=_page_state(page.url,path,"",response.status)
            if state:
                return "",state
            preset=_preset(first,last,datetime.now(ZONE).date()) if path==HOME else ""
            switched=False
            evidence={}
            for delay in (950,1000,1500,2000):
                await page.wait_for_timeout(delay)
                text,state=await panel(path)
                if state=="account_missing":
                    continue
                if state:
                    return "",state
                evidence=await probe(path)
                if path!=HOME:
                    sample=traffic_cards(text,evidence.get("cards",[]),conflicts)
                    observed.update(evidence.get("labels",[]))
                    data.update((k,v) for k,v in sample.items() if k not in TRAFFIC)
                    _accumulate(data,sample,conflicts)
                    if data and (delay!=950 or all(k in data for k in QUALITY)):
                        break
                    continue
                calendar,rolling=overview_panel(evidence,first,last,preset)
                values["home"]=calendar
                if not evidence.get("scoped") and not rolling:
                    values["home"]=home(text,first,last)
                if values["home"]:
                    break
                if rolling:
                    values["rolling"]={"fields":rolling,"checked":int(time.time())}
                    if evidence.get("window"):
                        values["rolling"]["window"]=evidence["window"]
                    if delay!=950 and (not preset or preset not in text):
                        break
                if not switched and preset and delay<=1500 and preset in text and allowed():
                    tab=page.get_by_role("tab",name=preset,exact=True)
                    switched=True
                    if (await tab.count()==1 and await tab.is_visible() and
                            await tab.evaluate("""e=>e.getAttribute('aria-selected')==='false' &&
                                !e.closest('a,form,[disabled],[aria-disabled=true]') &&
                                !!e.closest('[role=tablist]')""") and allowed()
                            and not _page_state(page.url,path,"")):
                        await tab.click(timeout=1800)
                        text=""
            if path==HOME:
                logging.getLogger(__name__).info(
                    "creator home account=%s labels=%d markers=%d candidates=%d cards=%d selected=%s calendar=%d rolling=%d periods=%d nodes=%d kind=%s grouped=%s core=%d compared=%d compact=%d bound=%d layout=%s",
                    account_id,len(evidence.get("labels",[])),evidence.get("markers",0),evidence.get("candidates",0),
                    len(evidence.get("cards",[])),bool(evidence.get("selected")),len(values["home"]),
                    len(values.get("rolling",{}).get("fields",{})),evidence.get("periods",0),
                    evidence.get("distinctNodes",0),evidence.get("periodKind","unknown"),bool(evidence.get("grouped")),
                    evidence.get("summaryMask",0),evidence.get("compared",0),
                    evidence.get("compact",0),evidence.get("bound",0),evidence.get("layout",{}))
            return text,state or ("" if text else "no_panel")

        async def check_interruption(path,previous_url,stage,exc):
            """Recheck visible platform signals before scheduling any retry."""
            reason=await check_profile()
            if reason or not allowed():
                return reason or "manual",False
            target=path
            if (stage=="overview" and page.url==previous_url
                    and previous_url.startswith(ORIGIN+"/creator-micro/")):
                target=urlsplit(previous_url).path
            try:
                shell=await page.locator("body").inner_text(timeout=1200)
            except Exception:
                return _page_state(page.url,target,"") or "interrupted",False
            reason=_page_state(page.url,target,shell) or await check_profile()
            if reason:
                return reason,False
            if "抖音号" in shell and not matches(shell,number):
                return "identity",False
            return "interrupted",bool(shell.strip() and type(exc).__name__=="TimeoutError")

        async def extra_traffic(path,data,conflicts,observed):
            """Read the same work across overview, traffic and expansion renders."""
            if all(k in data for k in TRAFFIC):
                return "","overview"
            tab=page.get_by_text("流量分析",exact=True).filter(visible=True)
            if not allowed() or await tab.count()!=1 or not await tab.is_visible():
                return "","tab_missing"
            if not await tab.evaluate("""e=>{
                const t=e.closest('[role=tab],.semi-tabs-tab,.ant-tabs-tab');
                return !!t && !e.closest('a,form,dialog,[disabled],[aria-disabled=true],[contenteditable=true]')
                    && !!t.closest('[role=tablist],.semi-tabs-bar,.ant-tabs-nav,div[id^="garfish_app_for_creator_mono_pc"]');
            }"""):
                return "","tab_unverified"
            if not allowed() or _page_state(page.url,path,""):
                return "changed","stopped"
            await tab.click(timeout=1800)
            expanded=False
            phase="missing"
            for delay in (750,1000,1500):
                await page.wait_for_timeout(delay)
                traffic,state=await panel(path)
                if state:
                    return state,"stopped"
                # Lazy sources can exist without an expand control. The probe
                # checks the active tab and the adjacent work section itself.
                evidence=await probe(path,traffic=True,reveal=delay==1000 and "dou_plus" not in data)
                for marker in ("sourceMarker","paidMarker","sourceRevealed"):
                    if evidence.get(marker) is True:
                        observed.add(marker)
                layout=evidence.get("sourceLayout")
                if layout in _SOURCE_LAYOUTS:
                    observed.add("layout_"+layout)
                binding=evidence.get("paidBinding")
                if binding in ("marker","ambiguous","position","boundary","unit","paired","nested","nested_row","nested_duplicate",
                               "nested_boundary","nested_scope","nested_chart","nested_heading","nested_tab","nested_layout","nested_conflict",
                               "separate","table","source","row","other_section"):
                    observed.add("binding_"+binding)
                if evidence.get("tabActive") is True:
                    observed.add("tab_active")
                if evidence.get("flatTraffic") is True:
                    observed.add("flat_traffic")
                if evidence.get("inactive"):
                    phase="inactive"
                    continue
                traffic=evidence.get("panel",traffic)
                if re.search("加载失败|页面出错|请求失败",traffic):
                    return "","load_error"
                observed.update(evidence.get("labels",[]))
                if (evidence.get("paneId") or evidence.get("activePane") is True) and isinstance(evidence.get("panel"),str):
                    observed.add("active_pane")
                    if evidence.get("sourceVisible") is True or re.search(r"(?m)^[ \t]*(?:流量来源|额外流量|来源分布|流量来源分布|播放来源)[ \t]*[:：]?[ \t]*$",traffic):
                        observed.add("source_panel")
                    if evidence.get("sourceHeading") is True:
                        observed.add("source_heading")
                    if evidence.get("sourceBreakdown") is True:
                        observed.add("source_breakdown")
                    if evidence.get("paidRow") is True or re.search(r"DOU\s*[+＋]",traffic,re.I):
                        observed.add("paid_in_panel")
                    if evidence.get("playColumn") is True:
                        observed.add("play_column")
                    if evidence.get("paidShare") is True:
                        observed.add("paid_share")
                    sample=traffic_cards(traffic,evidence.get("cards",[]),conflicts)
                    _accumulate(data,sample,conflicts)
                if any(k in data for k in TRAFFIC):
                    phase="parsed"
                if all(k in data for k in TRAFFIC):
                    break
                if not expanded and delay!=1500:
                    pane=evidence.get("paneId")
                    label=evidence.get("paneLabel")
                    if isinstance(pane,str) and re.fullmatch(r"[A-Za-z0-9_:-]{1,100}",pane):
                        scope=page.locator('[id="'+pane+'"]')
                    elif isinstance(label,str) and re.fullmatch(r"[A-Za-z0-9_:-]{1,100}",label):
                        scope=page.locator('[role=tabpanel][aria-labelledby="'+label+'"]').filter(visible=True)
                    elif evidence.get("flatTraffic") is True:
                        scope=page.locator('div[id^="garfish_app_for_creator_mono_pc"]').filter(visible=True)
                    elif evidence.get("adjacentSource") is True:
                        scope=tab.locator("xpath=ancestor-or-self::*[@role='tablist'][1]/following-sibling::*[1]")
                    else:
                        # An unbound tab must not expand another section's control.
                        continue
                    if await scope.count()!=1:
                        continue
                    more=scope.get_by_text("展开更多",exact=True).filter(visible=True)
                    if (await more.count()==1 and await more.is_visible()
                            and await more.evaluate("""(e,layout)=>{
                                if(layout==='flat'){
                                    const app=e.closest('div[id^="garfish_app_for_creator_mono_pc"]');
                                    if(!app || e.closest('[role=tabpanel],[aria-labelledby],nav,aside'))return false;
                                    const selected=[...app.querySelectorAll('[role=tab][aria-selected=true],.semi-tabs-tab-active,.ant-tabs-tab-active')].filter(n=>n.getClientRects().length);
                                    if(selected.length!==1 || selected[0].innerText.trim()!=='流量分析' ||
                                       !(selected[0].compareDocumentPosition(e)&Node.DOCUMENT_POSITION_FOLLOWING))return false;
                                    let box=e.parentElement;
                                    while(box && box!==app && box.innerText.length<=2500 && !box.querySelector('[role=tab]')){
                                        if(/其他作品|同类作品|同行|对标|作品对比/.test(box.innerText))return false;
                                        if(/平均播放时长|完播率|流量来源|额外流量/.test(box.innerText))break;
                                        box=box.parentElement;
                                    }
                                    if(!box || box===app || box.innerText.length>2500 || box.querySelector('[role=tab]'))return false;
                                }else if(layout==='adjacent'){
                                    let block=e,bar;
                                    while(block && !(bar=block.previousElementSibling)?.matches('[role=tablist]'))block=block.parentElement;
                                    if(!block || !bar || !block.closest('div[id^="garfish_app_for_creator_mono_pc"]'))return false;
                                    const active=[...bar.querySelectorAll('[role=tab][aria-selected=true]')].filter(t=>t.getClientRects().length);
                                    if(active.length!==1 || active[0].innerText.trim()!=='流量分析' ||
                                       !/流量来源|额外流量|来源分布|播放来源/.test(block.innerText+' '+(block.getAttribute('aria-label')||'')) ||
                                       /其他作品|同类作品|同行|对标|作品对比/.test(block.innerText))return false;
                                }
                                const box=e.closest('[role=tabpanel],.semi-tabs-pane,.ant-tabs-tabpane,div[id^="garfish_app_for_creator_mono_pc"]');
                                return !!box && /流量来源|额外流量|来源分布|完播率|平均播放时长/.test(box.innerText)
                                    && !e.closest('a,form,dialog,[disabled],[aria-disabled=true],[aria-hidden=true],[contenteditable=true]')
                                    && !e.querySelector('a,button,input,form');
                            }""","flat" if evidence.get("flatTraffic") else "adjacent" if evidence.get("adjacentSource") else "") and allowed() and not _page_state(page.url,path,"")):
                        await more.click(timeout=1500)
                        expanded=True
            return "",("expanded_"+phase if expanded else phase)

        values={"home":{},"details":{}}
        def finish(state):
            with get_session() as db:
                if not unchanged(db.get(model,account_id)) or not allowed():
                    return {},"risk_deferred:changed"
            if not state:
                return values,""
            if state in ("identity","account_missing","manual","login","redirect","changed"):
                return {},"risk_deferred:"+state
            error={"limited":"访问频繁","verification":"安全验证"}.get(state,"risk_deferred:"+state)
            result=values if values["home"] or values["details"] or values.get("rolling") else {}
            return {**result,"state":state},error

        try:
            page.on("response",observe)
            # A calendar tab rejected by the account probe must not be
            # re-read through a weaker text-only selected-tab fallback.
            _,state=await visible(HOME)
            if state:
                return finish(state)
            if values["home"]:
                values.pop("rolling",None)
            for slot,item in enumerate(items):
                try:
                    stage="overview"
                    previous_url=page.url
                    path="/creator-micro/work-management/work-detail/"+item+"?enter_from=content"
                    data,conflicts,observed={},set(),set()
                    text,state=await visible(path,data,conflicts,observed)
                    if state:
                        return finish(state)
                    if data:
                        values["details"][item]=data
                    stage="traffic"
                    state,phase=await extra_traffic(path,data,conflicts,observed)
                    if state:
                        return finish(state)
                    if data:
                        if "dou_plus" not in data:
                            data["dou_plus_status"]=_paid_status(phase,observed,conflicts)
                        values["details"][item]=data
                    else:
                        values["details"].pop(item,None)
                    logging.getLogger(__name__).info(
                        "creator traffic account=%s slot=%s phase=%s duration=%s completion=%s bounce=%s paid=%s labels=%d conflicts=%d paid_label=%s paid_state=%s pane=%s source=%s tab_active=%s play_column=%s paid_share=%s flat_traffic=%s heading=%s share_rows=%s source_marker=%s paid_marker=%s revealed=%s binding=%s source_layout=%s",
                        account_id,slot+1,phase,"average_seconds" in data,"completion_pct" in data,
                        "bounce_pct" in data,"dou_plus" in data,len({k for k in observed if not k.startswith(("binding_","layout_"))}-{"source_panel","paid_in_panel","active_pane","tab_active","play_column","paid_share","flat_traffic","source_heading","source_breakdown","sourceMarker","paidMarker","sourceRevealed"}),len(conflicts),
                        "paid_in_panel" in observed or any(str(k).lower().startswith("dou+") for k in observed),
                        "observed" if "dou_plus" in data else _paid_status(phase,observed,conflicts),
                        "active_pane" in observed,"source_panel" in observed,"tab_active" in observed,
                        "play_column" in observed,"paid_share" in observed,"flat_traffic" in observed,
                        "source_heading" in observed,"source_breakdown" in observed,
                        "sourceMarker" in observed,"paidMarker" in observed,"sourceRevealed" in observed,
                        next((k for k in ("paired","nested_row","nested","row","source","table","unit","nested_duplicate",
                                          "nested_boundary","nested_scope","nested_chart","nested_heading","nested_tab","nested_layout","nested_conflict","separate",
                                          "other_section","position","boundary","ambiguous","marker") if "binding_"+k in observed),"-"),
                        next((k for k in _SOURCE_LAYOUTS if "layout_"+k in observed),"-"))
                except Exception as exc:
                    logging.getLogger(__name__).info("creator detail stopped account=%s slot=%s stage=%s error=%s",
                                                     account_id,slot+1,stage,type(exc).__name__)
                    state,retry=await check_interruption(path,previous_url,stage,exc)
                    result,error=finish(state)
                    if result.get("state")=="interrupted" and retry:
                        result.update(signal="detail_timeout",completed=slot)
                    return result,error
            return finish(await check_profile())
        finally:
            page.remove_listener("response",observe)
            await runtime.browser.finish_page(identity,page)
    data,err=await runtime.engine.guarded_read_pair(account_id,kind,"creator-report:"+str(account_id),collect,empty_result={})
    if err and not data:
        reason=str(err).removeprefix("risk_deferred:")
        if reason in ("manual","identity","account_missing","changed","login","redirect"):
            return {"state":reason}
        if str(err).startswith("risk_deferred:"):
            # Admission may have changed while the account lock was queued.
            latest=runtime.engine.risk.preflight(account_id,kind)
            return {"state":"guarded"} if latest.allowed else _deferred(latest)
        return {"state":"unavailable"}
    return data


def _key(wb,key,start,last):
    try:
        records=catalog.rows(wb.source,"SELECT login_revision FROM douyinaccount WHERE platform='douyin' AND id=?",(key[1],))
    except sqlite3.Error:
        return None
    if len(records)!=1 or type(records[0]["login_revision"]) is not int:
        return None
    return (key[1]+"/"+str(records[0]["login_revision"]),start.date().isoformat(),last.date().isoformat())


def cached(wb,key,start,last):
    return snapshot(wb,key,start,last)[:2]


STATES={"batch":"后续作品明细已排队","interrupted":"作品页读取中断，保留已核实数据","reading":"正在读取创作者中心","waiting":"等待平台操作间隔后自动重试","pacing":"仍在平台操作间隔内",
        "guarded":"平台暂缓读取","paused":"连续暂缓，自动复查已暂停，可稍后手动刷新","manual":"账号页面正在使用","identity":"创作者账号标识不一致或不完整",
        "account_missing":"未检测到可核实的创作者账号标识","login":"创作者中心提示登录",
        "redirect":"未打开目标统计页","no_panel":"统计区域尚未加载",
        "verification":"平台要求安全验证，已暂停读取，请到账号页面完成验证","limited":"平台限制访问，已暂停读取",
        "changed":"登录状态已变化","unavailable":"未取得有效响应","period":"未核实所选周期的首页数据",
        "verified":"已核实首页数据"}


def snapshot(wb,key,start,last):
    """Return statistics and their status from one committed row."""
    empty=({},{},"")
    if key[0]!="douyin" or not hasattr(wb,"history"):
        return empty
    args=_key(wb,key,start,last)
    if not args:
        return empty
    try:
        with closing(wb.history.connect()) as db:
            row=db.execute("SELECT payload,checked FROM creator_reports WHERE account=? AND first=? AND last=?",args).fetchone()
        if not row:
            return empty
        payload=json.loads(row[0])
        status=payload.get("state","unavailable")
        due=payload.get("retry_at")
        if status in ("reading","waiting","batch") and time.time()-max(row[1],due or 0)>300:
            status="unavailable"
        note=STATES.get(status,STATES["unavailable"])
        if payload.get("signal")=="bridge_timeout":
            note="等待创作者中心返回数据超时，已保留上次核实的指标"
        if payload.get("signal")=="network_backoff":
            note="网络异常，等待恢复"
        if status in ("guarded","waiting","batch","interrupted") and type(due) is int:
            note+=datetime.fromtimestamp(due,ZONE).strftime("，%m-%d %H:%M:%S 后自动复查（北京时间）")
        elif status in ("guarded","pacing"):
            note+="，尚无确定复查时间"
        data=payload.get("details",{})
        quality=sum(any(k in fields for k in QUALITY) for fields in data.values())
        paid=sum("dou_plus" in fields for fields in data.values())
        note="创作者中心补采 · "+note+f" · 已核实作品明细 {len(data)} 条"
        if data:
            counts=[str(sum(k in fields for fields in data.values())) for k in QUALITY]
            note+=f" · 有观看质量指标 {quality} 条（平均时长、完播率、2 秒跳出率分别覆盖 {'、'.join(counts)} 条） · 有 DOU+ 播放数据 {paid} 条"
            cached_paid=sum("dou_plus" in v and v.get("dou_plus_cached") is True for v in data.values())
            if cached_paid:
                note+=f"（其中 {cached_paid} 条沿用上次核实值）"
        if not payload.get("home"):
            reference=rolling_note(payload.get("rolling"))
            if reference:
                note+="\n\n"+reference
        return payload.get("home",{}),data,note
    except (sqlite3.Error,ValueError,TypeError,OverflowError):
        return empty


def collection_note(wb,key,start,last):
    return snapshot(wb,key,start,last)[2]


def _missing_paid(payload):
    """A missing source or count warrants one bounded follow-up per published work."""
    details=payload.get("details")
    checked=payload.get("paid_checked",[])
    if not isinstance(details,dict) or not isinstance(checked,list) or len(checked)>=30:
        return []
    return [item for item,values in details.items()
            if isinstance(item,str) and re.fullmatch("[0-9]{12,24}",item)
            and item not in checked and isinstance(values,dict) and "dou_plus" not in values
            and values.get("dou_plus_status") in (None,"unconfirmed","unparsed","unavailable","no_tab")]


def _table_recheck_items(payload):
    """Reader 14 finished these works without binding a verified traffic source."""
    old=payload.get("paid_checked")
    checked=payload.get("paid_table_checked",[])
    details=payload.get("details")
    if (payload.get("reader")!=14 or not isinstance(details,dict) or
            any(not isinstance(ids,list) or len(ids)>30 or any(
                not isinstance(i,str) or not re.fullmatch("[0-9]{12,24}",i) for i in ids)
                for ids in (old,checked)) or len(checked)>=30):
        return []
    return [i for i in dict.fromkeys(old) if i not in checked and isinstance(fields:=details.get(i),dict)
            and fields.get("dou_plus_status")=="unconfirmed" and "dou_plus" not in fields
            and "previous_dou_plus" not in fields and all(type(fields.get(k)) in (int,float) for k in QUALITY)]


def _viewport_items(payload):
    """One bounded upgrade for previously checked but unconfirmed source panels."""
    previous=payload.get("paid_table_checked")
    paid=payload.get("paid_checked")
    if not previous or any(not isinstance(ids,list) or len(ids)>30 or any(
            not isinstance(i,str) or not re.fullmatch("[0-9]{12,24}",i) for i in ids)
            for ids in (previous,paid)):
        return []
    return _table_recheck_items(dict(payload,paid_checked=[i for i in previous if i in paid],
        paid_table_checked=payload.get("paid_view_checked",[])))


def _source_items(payload):
    """One migration for already visited flat views, limited to unresolved rows."""
    visited=payload.get("paid_view_checked")
    tables=payload.get("paid_table_checked")
    if not visited or not isinstance(tables,list) or not isinstance(visited,list) or len(visited)>30:
        return []
    if any(not isinstance(i,str) or i not in tables for i in visited):
        return []
    return _viewport_items(dict(payload,paid_table_checked=visited,
                                paid_view_checked=payload.get("paid_source_checked",[])))


def _latest_table_period(db,account,first,last,now):
    # Reopening an older report may give it a newer checked timestamp.
    row=db.execute("""SELECT first,last FROM creator_reports WHERE account=? AND last<=?
                      AND date(first,'+0 days')=first AND date(last,'+0 days')=last
                      AND julianday(last)-julianday(first) BETWEEN 0 AND 30
                      ORDER BY last DESC,first DESC LIMIT 1""",
                   (account,datetime.fromtimestamp(now,ZONE).date().isoformat())).fetchone()
    return row is not None and tuple(row)==(first,last)


def resume_recent(wb):
    """Resume only the latest recent unfinished request. Never recreate a delivery."""
    if _LOCK.locked() or not getattr(wb,"xhs_auto_token",None) or wb.stop_event.is_set():
        return
    now=int(time.time())
    with closing(wb.history.connect()) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='creator_reports'").fetchone():
            return
        rows=db.execute("""SELECT account,first,last,checked,payload FROM creator_reports
                           WHERE checked>=? ORDER BY checked DESC LIMIT 32""",(now-7*86400,)).fetchall()
    selected={}
    recent=set()
    table_upgrades=set()
    blocked=set()
    for account,first,last,checked,raw in rows:
        if not re.fullmatch(r"[1-9][0-9]{0,15}/[0-9]+",account):
            continue
        try:
            payload=json.loads(raw)
            if not isinstance(payload,dict):
                continue
            # One upgrade retry for the latest empty legacy report per login.
            # Even an unsuccessful new attempt carries a reader version.
            legacy=(account not in recent and 1800<=now-checked and
                    set(payload)=={"home","details","state"} and
                    payload["home"]=={} and payload["details"]=={} and
                    payload["state"] in ("identity","guarded"))
            # 783 could lose the next ordinary interval after the second
            # preflight. Recheck only the latest empty report for this login.
            stranded=(account not in recent and 300<=now-checked<=86400 and
                      payload.get("reader")==2 and payload.get("state")=="pacing"
                      and not payload.get("home") and not payload.get("details") and
                      "retry_at" not in payload)
            basic_only=(account not in recent and 300<=now-checked<=86400 and
                        payload.get("reader")==2 and payload.get("state")=="period" and
                        bool(payload.get("details")) and not any(
                            k in fields for fields in payload["details"].values()
                            for k in ("average_seconds","completion_pct","bounce_pct","dou_plus")))
            # 784 retained basic counters, sometimes only DOU+ and no quality
            # metrics. Upgrade one recent request per current login exactly once.
            incomplete=(account not in recent and 300<=now-checked<=86400*7 and
                        payload.get("reader")==3 and payload.get("state") in ("period","verified","interrupted")
                        and "retry_at" not in payload and isinstance(payload.get("details"),dict)
                        and (not payload.get("home") or any(
                            isinstance(fields,dict) and not all(k in fields for k in TRAFFIC)
                            for fields in payload["details"].values())))
            missing_summary=(account not in recent and 300<=now-checked<=7*86400 and
                             payload.get("reader") in (4,5,6,7,8,9,10,11,12) and (payload.get("state") in ("period","verified") or
                             (payload.get("reader")==6 and payload.get("state")=="unavailable" and payload.get("details"))) and
                             "retry_at" not in payload and ((not payload.get("home") and not payload.get("rolling")) or
                             (payload.get("reader") in (5,6) and isinstance(payload.get("details"),dict) and any(
                                 isinstance(v,dict) and "dou_plus" not in v for v in payload["details"].values()))))
            paid_gap=(account not in recent and _PAID_RECHECK_AGE<=now-checked<=7*86400
                      and payload.get("reader") in (13,_READER) and payload.get("state") in ("verified","period")
                      and "retry_at" not in payload and bool(_missing_paid(payload)))
            if account not in recent and payload.get("state") in (
                    "limited","login","verification","changed","identity","account_missing","manual","paused"):
                blocked.add(account)
            table_gap=(account not in blocked and _PAID_RECHECK_AGE<=now-checked<=7*86400
                       and payload.get("state") in ("period","verified") and "retry_at" not in payload
                       and bool(_table_recheck_items(payload) or _viewport_items(payload) or _source_items(payload)))
            table_pending=payload.get("paid_table_retry") is True
            recent.add(account)
            other_upgrade=legacy or stranded or basic_only or incomplete or missing_summary or paid_gap
            if not (other_upgrade or table_gap):
                if now-checked>86400:
                    continue
                if payload.get("state") in ("guarded","batch") or (payload.get("state") in ("waiting","interrupted") and "retry_at" in payload):
                    if type(payload.get("retry_at")) is not int or not checked<payload["retry_at"]<=now:
                        continue
                    if payload.get("expires",now+1)<=now or payload.get("deferrals",0)>_MAX_DEFERRALS:
                        continue
                elif now-checked<300 or (payload and payload.get("state") not in ("waiting","reading")):
                    continue
            if table_gap or table_pending:
                with closing(wb.history.connect()) as db:
                    latest=_latest_table_period(db,account,first,last,now)
                if account in blocked or not latest:
                    if table_pending or not other_upgrade:
                        continue
                    table_gap=False
            start=datetime.strptime(first,"%Y-%m-%d").replace(tzinfo=ZONE)
            end=datetime.strptime(last,"%Y-%m-%d").replace(tzinfo=ZONE)+timedelta(days=1)
        except (TypeError,ValueError,OverflowError):
            continue
        if start.timestamp()>now or not 0<(end-start).days<=31:
            continue
        key=("douyin",account.split("/")[0])
        if _key(wb,key,start,end-timedelta(microseconds=1))!=(account,first,last):
            continue
        if not selected:
            bounds=(start,end)
        if bounds==(start,end):
            selected[key]=(account,first,last,checked,raw)
            if table_gap or table_pending:
                table_upgrades.add(key)
    if selected and wb.upstream_status.status(max_age=2).get("ready"):
        report={"start":bounds[0].isoformat(),"end":bounds[1].isoformat(),
                "accounts":[{"platform":p,"account_id":a} for p,a in selected]}
        return request_insights(wb,report,resume=selected,table_upgrades=table_upgrades)


def request_insights(wb,report,*,resume=None,table_upgrades=()):
    token=getattr(wb,"xhs_auto_token",None)
    if not token:
        return
    start,end,last,_=period(report)
    if (last-start).days>31:
        return
    accounts={k:v for k,v in scope(report).items() if k[0]=="douyin" and re.fullmatch("[1-9][0-9]{0,15}",k[1])}
    if not accounts:
        return
    rows=published(wb.source,start,end,accounts)
    def worker():
        if not _LOCK.acquire(False):
            return
        try:
            with closing(wb.history.connect()) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS creator_reports(account TEXT,first TEXT,last TEXT,
                           checked INTEGER,payload TEXT,PRIMARY KEY(account,first,last))""")
                for key in accounts:
                    args=_key(wb,key,start,last)
                    if not args:
                        continue
                    if wb.stop_event.is_set():
                        return
                    found=db.execute("SELECT checked,payload FROM creator_reports WHERE account=? AND first=? AND last=?",args).fetchone()
                    now=int(time.time())
                    previous=json.loads(found[1]) if found else {}
                    if resume is not None and (
                            not found or (*args,found[0],found[1])!=resume.get(key)):
                        continue
                    if resume is None and found:
                        due=previous.get("retry_at")
                        if type(due) is int and due>now:
                            continue
                        if not isinstance(due,int) and now-found[0] < (300 if not previous or previous.get("state") in ("reading","waiting","unavailable","paused") else 1800):
                            continue
                    items=[str(w["item_id"]) for w in rows if w["key"]==key and re.fullmatch("[0-9]{12,24}",str(w["item_id"]))]
                    known=previous.get("details",{})
                    items.sort(key=lambda item:item in known)
                    attempted=previous.get("attempted",[]) if resume is not None else []
                    summary_only=False
                    paid_checked=previous.get("paid_checked",[])
                    table_checked=previous.get("paid_table_checked",[])
                    table_retry=resume is not None and key in table_upgrades
                    view_retry=table_retry and (previous.get("paid_view_retry") is True or
                        (previous.get("state") in ("period","verified") and not _table_recheck_items(previous)
                         and bool(_viewport_items(previous))))
                    source_retry=table_retry and not view_retry and (previous.get("paid_source_retry") is True or
                        (previous.get("state") in ("period","verified") and not _table_recheck_items(previous)
                         and bool(_source_items(previous))))
                    reservation=("paid_source_checked" if source_retry else
                                 "paid_view_checked" if view_retry else "paid_table_checked")
                    if view_retry or source_retry:
                        table_checked=previous.get(reservation,[])
                    if table_retry and not _latest_table_period(db,*args,now):
                        continue
                    if table_retry:
                        attempted=[]  # The durable per-work reservations bound this separate pass.
                    paid_retry=table_retry or (resume is not None and (previous.get("paid_retry") is True or
                                (previous.get("reader") in (13,_READER) and previous.get("state") in ("period","verified")
                                 and now-found[0]>=_PAID_RECHECK_AGE and bool(_missing_paid(previous)))))
                    if resume is not None:
                        # An absent promoted-traffic card is not evidence of
                        # zero, nor a reason to revisit every completed detail.
                        summary_only=not paid_retry and (previous.get("summary_only") is True or (
                            previous.get("reader") in (4,7,8,9,10,11,12) and previous.get("state")=="period"
                            and all(all(k in known.get(i,{}) for k in QUALITY) for i in items)))
                        if summary_only:
                            items=[]
                        # Keep the platform deadline but start an upgraded pass
                        # with the work that still lacks one of the four fields.
                        if previous.get("reader") in (3,5,6) and previous.get("state") not in ("batch","guarded","waiting"):
                            attempted=[]
                        items=[i for i in items if not all(k in known.get(i,{}) for k in TRAFFIC)]
                        if paid_retry:
                            wanted=(_source_items(previous) if source_retry else _viewport_items(previous) if view_retry else
                                    _table_recheck_items(previous) if table_retry else _missing_paid(previous))
                            checked=table_checked if table_retry else paid_checked
                            if table_retry:
                                # Retire local catalog mismatches without counting them as platform reads.
                                published_ids=set(items)
                                table_checked=checked=checked+[i for i in wanted if i not in published_ids]
                                wanted=[i for i in wanted if i in published_ids]
                            items=list(dict.fromkeys(i for i in items if i in wanted))[:max(0,30-len(checked))]
                            if not items:
                                # The original report may contain a work that was removed or reassigned.
                                # Retire the local lookup without opening an unrelated account or work.
                                with db:
                                    previous[reservation if table_retry else "paid_checked"]=(checked+wanted)[:30]
                                    previous.pop("paid_view_retry",None)
                                    previous.pop("paid_source_retry",None)
                                    previous.pop("paid_retry",None)
                                    previous.pop("paid_table_retry",None)
                                    if previous.get("state") in ("reading","batch","waiting","guarded","interrupted"):
                                        previous["state"]="verified" if previous.get("home") else "period"
                                        for name in ("retry_at","attempted","signal"):
                                            previous.pop(name,None)
                                    db.execute("UPDATE creator_reports SET payload=? WHERE account=? AND first=? AND last=? AND payload=?",
                                               (json.dumps(previous),*args,found[1]))
                                continue
                    items=[item for item in items if item not in attempted][:max(0,30-len(attempted))]
                    if resume is not None and args!=resume[key][:3]:
                        continue
                    reading={**previous,"reader":_READER,"state":"reading","summary_only":summary_only,"paid_retry":paid_retry}
                    if table_retry:
                        # Reserve before dispatch: a process exit or transport timeout must not replay a work.
                        reading["paid_table_retry"]=True
                        reading[reservation]=table_checked+items[:3]
                        if view_retry:
                            reading["paid_view_retry"]=True
                        if source_retry:
                            reading["paid_source_retry"]=True
                    reading_raw=json.dumps(reading)
                    with db:
                        if table_retry:
                            reserved=db.execute("""UPDATE creator_reports SET checked=?,payload=? WHERE account=? AND first=?
                                                AND last=? AND checked=? AND payload=?""",(now,reading_raw,*args,*found))
                            if reserved.rowcount!=1:
                                continue
                        else:
                            db.execute("INSERT OR REPLACE INTO creator_reports VALUES (?,?,?,?,?)",(*args,now,reading_raw))
                    dispatched=time.monotonic()
                    try:
                        result=catalog.call(wb.upstream_port,"/api/mediahub/report-read?account_id="+key[1],
                                    {"start":args[1],"last":args[2],"items":items[:3],"revision":int(args[0].split("/")[1])},timeout=_REPORT_READ_TIMEOUT,xhs_auto_token=token)
                    except (OSError,ValueError) as exc:
                        timed_out=isinstance(getattr(exc,"reason",exc),TimeoutError)
                        result={"state":"interrupted","signal":"bridge_timeout"} if timed_out else {}
                    if not isinstance(result,dict):
                        result={}
                    state=result.get("state")
                    if state not in STATES:
                        state=("verified" if result.get("home") else "period" if "home" in result else "unavailable")
                    incoming=result.get("details",{})
                    for ident,fields in incoming.items():
                        if ident in items[:3] and fields:
                            known[ident]=_merge_detail(known.get(ident,{}),fields)
                    payload={"home":{**previous.get("home",{}),**(result.get("home") or {})},
                             "details":known,"state":state,"reader":_READER}
                    rolling=result.get("rolling") or previous.get("rolling")
                    if not payload["home"] and isinstance(rolling,dict) and rolling.get("fields"):
                        payload["rolling"]=rolling
                    finished=int(time.time())
                    _next_attempt(payload,result,previous if resume is not None else {},finished)
                    if table_retry:
                        if not (state in ("guarded","pacing") and "retry_at" in payload and not incoming):
                            table_checked=reading[reservation]
                    elif paid_retry and state in ("period","verified"):
                        # A completed visit with no explicit play count is still a completed attempt.
                        paid_checked=(paid_checked+items[:3])[:30]
                        table_checked=list(dict.fromkeys(table_checked+items[:3]))[:30]
                    elif state in ("period","verified") and paid_checked:
                        table_checked=list(dict.fromkeys(table_checked+[i for i in items[:3] if i in paid_checked and incoming.get(i)]))[:30]
                    if paid_checked:
                        payload["paid_checked"]=paid_checked
                    if source_retry:
                        payload["paid_table_checked"]=previous["paid_table_checked"]
                        payload["paid_view_checked"]=previous["paid_view_checked"]
                        payload["paid_source_checked"]=table_checked
                    elif view_retry:
                        payload["paid_table_checked"]=previous["paid_table_checked"]
                        payload["paid_view_checked"]=table_checked
                        payload["paid_source_checked"]=table_checked
                    elif table_checked:
                        payload["paid_table_checked"]=table_checked
                        # This build already probes the viewport during any
                        # normal paid retry. Do not schedule the upgrade too.
                        payload["paid_view_checked"]=table_checked
                        payload["paid_source_checked"]=table_checked
                    # Keep the three-work limit per visit. Only continue after
                    # verified progress, once per work and at most 30 per cycle.
                    if state in ("verified","period") and (paid_retry or any(incoming.get(i) for i in items[:3])):
                        if len(items)>3:
                            payload.update(state="batch",retry_at=finished+300,attempted=attempted+items[:3])
                    elif "retry_at" in payload:
                        if summary_only:
                            payload["summary_only"]=True
                        completed=result.get("completed",0)
                        if payload.get("signal")=="detail_timeout" and type(completed) is int and 0<completed<3:
                            attempted=attempted+items[:completed]
                        if attempted:
                            payload["attempted"]=attempted
                    if paid_retry and "retry_at" in payload:
                        payload["paid_retry"]=True
                        if table_retry:
                            payload["paid_table_retry"]=True
                            if view_retry:
                                payload["paid_view_retry"]=True
                            if source_retry:
                                payload["paid_source_retry"]=True
                    with db:
                        sql="UPDATE creator_reports SET checked=?,payload=? WHERE account=? AND first=? AND last=?"
                        params=(finished,json.dumps(payload),*args)
                        if table_retry:
                            sql+=" AND payload=?"
                            params+= (reading_raw,)
                        if db.execute(sql,params).rowcount!=1:
                            continue
                    wb.creator_report_version=str(time.time_ns())
                    getattr(wb,"logger",logging.getLogger(__name__)).info(
                        "creator report account=%s state=%s home_fields=%d work_details=%d requested=%d signal=%s retry_at=%s deferrals=%d rolling_fields=%d traffic=%s elapsed_ms=%d",
                        key[1],payload["state"],len(result.get("home",{})),len(incoming),len(items[:3]),
                        payload.get("signal","-"),payload.get("retry_at","-"),payload.get("deferrals",0),
                        len(result.get("rolling",{}).get("fields",{})),
                        {k:sum(k in v for v in incoming.values()) for k in TRAFFIC},round((time.monotonic()-dispatched)*1000))
        finally:
            _LOCK.release()
    thread=threading.Thread(target=worker,name="creator-report",daemon=True)
    thread.start()
    return thread
