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
  window.fetch=function(input,options){return originalFetch.call(this,scoped(input),options);};
  const originalOpen=XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open=function(method,url,...args){return originalOpen.call(this,method,scoped(url),...args);};
})();
