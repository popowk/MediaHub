/* Scoped transport fallback for dynamically constructed CreatorHub API URLs.
   Keep original external URLs and all already scoped paths unchanged. */
(() => {
  const prefix="/creatorhub";
  function scoped(value) {
    try {
      const url=new URL(value instanceof Request?value.url:value,location.href);
      if(url.origin!==location.origin)return value;
      if(!/^\/(?:api|static|guide)(?:\/|$)|^\/health$/.test(url.pathname))return value;
      url.pathname=prefix+url.pathname;
      return value instanceof Request?new Request(url.href,value):url.href;
    } catch (_) {return value;}
  }
  const originalFetch=window.fetch;
  const diagnostics=location.hostname==="127.0.0.1";
  let queue=[], timer=null, sending=false;
  function traceId(){
    return Array.from(crypto.getRandomValues(new Uint8Array(12)),x=>x.toString(16).padStart(2,"0")).join("");
  }
  function report(id,kind,route,start){
    if(!diagnostics)return;
    queue.push({id,kind,route:route.slice(0,240),elapsed_ms:Math.round(performance.now()-start)});
    if(queue.length>40)queue.shift();
    if(timer===null&&!sending)timer=setTimeout(flush,1000);
  }
  async function flush(){
    timer=null;
    if(sending||!queue.length)return;
    sending=true;
    const batch=queue.splice(0,20);
    try {
      const response=await originalFetch.call(window,"/api/http-diagnostics/browser",{
        method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify(batch),credentials:"same-origin",keepalive:true
      });
      if(!response.ok)throw new Error("diagnostic unavailable");
    }catch(_){
      // A failed diagnostic must not recurse or continuously add requests.
      // Keep a bounded queue, retry only when another event occurs.
      queue=batch.concat(queue).slice(-40);
      sending=false;
      return;
    }
    sending=false;
    if(queue.length)timer=setTimeout(flush,1000);
  }
  window.addEventListener("error",event=>{
    const element=event.target;
    if(!diagnostics||!(element instanceof HTMLImageElement))return;
    try{
      const u=new URL(element.currentSrc||element.src,location.href);
      if(u.origin===location.origin&&u.pathname.startsWith(prefix+"/api/"))
        report(traceId(),"resource_error",u.pathname,performance.now());
    }catch(_){}
  },true);
  window.fetch=async function(input,options){
    const target=scoped(input);
    const method=String(options?.method||(target instanceof Request?target.method:"GET")).toUpperCase();
    let local=false,route="";
    try {const u=new URL(target instanceof Request?target.url:target,location.href);
      local=u.origin===location.origin&&u.pathname.startsWith(prefix+"/api/");
      route=u.pathname;
    } catch (_) {}
    const signal=options?.signal||(target instanceof Request?target.signal:null);
    // Network failures before any response: retry only local GET requests.
    // Never replay submissions, aborts, external calls or HTTP error responses.
    for(let attempt=0;;attempt++){
      const traced=diagnostics&&local&&method==="GET";
      const id=traced?traceId():"";
      const started=performance.now();
      let requestOptions=options;
      if(traced){
        const headers=new Headers(options?.headers??(target instanceof Request?target.headers:undefined));
        headers.set("X-MediaHub-Trace",id);
        requestOptions={...options,headers};
      }
      try{
        const response=await originalFetch.call(this,target,requestOptions);
        if(traced&&attempt>0&&response.ok)report(id,"retry_ok",route,started);
        return response;
      }
      catch(error){
        if(traced&&!signal?.aborted&&error instanceof TypeError)report(id,"network_error",route,started);
        if(!local||method!=="GET"||attempt>=2||signal?.aborted||!(error instanceof TypeError))throw error;
        await new Promise(resolve=>setTimeout(resolve,180*(attempt+1)+Math.random()*120));
      }
    }
  };
  // Only entering the explicit Douyin aggregated inbox triggers one read sync.
  // Never replay POST, never send/reply to messages, keep server-side cooldown.
  let inboxPending=null;
  window.MediaHubInbox={
    ensure(){
      if(!diagnostics||document.hidden)return Promise.resolve(null);
      if(inboxPending)return inboxPending;
      inboxPending=(async()=>{
        try{
          const started=await originalFetch.call(window,"/api/inbox-sync",{method:"POST",credentials:"same-origin"});
          if(!started.ok)return null;
          let result=await started.json();
          for(let i=0;result.running&&i<450;i++){
            await new Promise(resolve=>setTimeout(resolve,4000));
            try{
              const response=await originalFetch.call(window,"/api/inbox-sync",{credentials:"same-origin"});
              if(response.ok)result=await response.json();
            }catch(_){}
          }
          return result;
        }catch(_){return null;}
      })().finally(()=>{inboxPending=null;});
      return inboxPending;
    }
  };
  const originalOpen=XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open=function(method,url,...args){return originalOpen.call(this,method,scoped(url),...args);};
})();
