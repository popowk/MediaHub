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
  window.fetch=async function(input,options){
    const target=scoped(input);
    const method=String(options?.method||(target instanceof Request?target.method:"GET")).toUpperCase();
    let local=false;
    try {const u=new URL(target instanceof Request?target.url:target,location.href);
      local=u.origin===location.origin&&u.pathname.startsWith(prefix+"/api/");
    } catch (_) {}
    const signal=options?.signal||(target instanceof Request?target.signal:null);
    // Network failures before any response: retry only local GET requests.
    // Never replay submissions, aborts, external calls or HTTP error responses.
    for(let attempt=0;;attempt++){
      try{return await originalFetch.call(this,target,options);}
      catch(error){
        if(!local||method!=="GET"||attempt>=2||signal?.aborted||!(error instanceof TypeError))throw error;
        await new Promise(resolve=>setTimeout(resolve,180*(attempt+1)+Math.random()*120));
      }
    }
  };
  const originalOpen=XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open=function(method,url,...args){return originalOpen.call(this,method,scoped(url),...args);};
})();
