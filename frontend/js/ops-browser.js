function ipcOpsBrowser(){
  let timer=null, countdown=null, epoch=0, pollInflight=false, session=null;
  let expiresAt=0, errorSource="", awaitingPair=false, baselineId="";
  const browserUrl=(sid, action)=>"/api/ops/sessions/"+encodeURIComponent(sid)+"/browser/"+action;
  async function request(method, sid, action, body){
    const response=await fetch(browserUrl(sid,action),{
      method, credentials:"same-origin", cache:"no-store",
      headers:body===undefined?undefined:{"Content-Type":"application/json"},
      body:body===undefined?undefined:JSON.stringify(body),
    });
    let data=null;
    try{ data=await response.json(); }catch{}
    if(!response.ok){
      const detail=data?.detail;
      const failure=new Error(typeof detail==="string"?detail:(detail?.message||"Request failed"));
      failure.code=detail?.code||"";
      throw failure;
    }
    return data;
  }
  const stopPoll=()=>{ if(timer){ clearInterval(timer); timer=null; } };
  const stopCountdown=()=>{ if(countdown){ clearInterval(countdown); countdown=null; } };
  const clearPair=(vm)=>{
    stopCountdown(); expiresAt=0; awaitingPair=false; baselineId="";
    vm.opsBrowserCode=""; vm.opsBrowserSecondsLeft=0;
  };
  const setError=(vm, error, source)=>{
    vm.opsBrowserError=error?.message||String(error||""); errorSource=source||"";
  };
  return {
    opsBrowser:null, opsBrowserCode:"", opsBrowserSecondsLeft:0, opsBrowserBusy:false, opsBrowserError:"",
    opsBrowserStart(){
      if(!timer) timer=setInterval(()=>{ this.opsBrowserPoll(); },2000);
      if(this.opsBrowserCode && !countdown){
        this.opsBrowserTickCode();
        countdown=setInterval(()=>{ this.opsBrowserTickCode(); },1000);
      }
      return this.opsBrowserPoll();
    },
    opsBrowserStop(){
      ++epoch; pollInflight=false; stopPoll(); stopCountdown(); this.opsBrowserBusy=false;
    },
    opsBrowserReset(){
      ++epoch; pollInflight=false; session=null; stopPoll(); stopCountdown();
      expiresAt=0; errorSource=""; awaitingPair=false; baselineId="";
      this.opsBrowser=null; this.opsBrowserCode=""; this.opsBrowserSecondsLeft=0; this.opsBrowserBusy=false; this.opsBrowserError="";
    },
    opsBrowserRefresh(){ return this.opsBrowserPoll(); },
    async opsBrowserPoll(){
      const sid=this.opsSessionId;
      if(!sid || pollInflight) return;
      const current=epoch;
      if(session!==sid){
        session=sid; this.opsBrowser=null; clearPair(this); this.opsBrowserError=""; errorSource="";
      }
      pollInflight=true;
      try{
        const data=await request("GET",sid,"state");
        if(current!==epoch || sid!==this.opsSessionId) return;
        this.opsBrowser=data;
        const conn=data?.connection;
        if(awaitingPair && conn?.status==="active" && conn.id!==baselineId) clearPair(this);
        if(errorSource==="poll"){ this.opsBrowserError=""; errorSource=""; }
      }catch(error){
        if(current!==epoch || sid!==this.opsSessionId) return;
        if(errorSource!=="action") setError(this,error,"poll");
      }finally{
        if(current===epoch) pollInflight=false;
      }
    },
    opsBrowserTickCode(){
      if(!this.opsBrowserCode) return;
      const remaining=Math.max(0,Math.ceil((expiresAt-Date.now())/1000));
      this.opsBrowserSecondsLeft=remaining;
      if(remaining<=0) clearPair(this);
    },
    async opsBrowserPair(){
      if(this.opsBrowserBusy) return;
      const sid=this.opsSessionId, current=epoch;
      if(!sid){ setError(this,new Error("Open a conversation first."),"action"); return; }
      this.opsBrowserBusy=true; this.opsBrowserError=""; errorSource="action";
      try{
        const data=await request("POST",sid,"pair",{});
        if(current!==epoch) return;
        baselineId=this.opsBrowser?.connection?.id||""; awaitingPair=true;
        expiresAt=Date.now()+(Number(data?.ttl_seconds)||300)*1000;
        this.opsBrowserCode=data.code; this.opsBrowserTickCode();
        stopCountdown(); countdown=setInterval(()=>{ this.opsBrowserTickCode(); },1000);
        if(!timer) timer=setInterval(()=>{ this.opsBrowserPoll(); },2000);
      }catch(error){
        if(current===epoch) setError(this,error,"action");
      }finally{
        if(current===epoch) this.opsBrowserBusy=false;
      }
    },
    async opsBrowserAction(action){
      if(this.opsBrowserBusy) return;
      const sid=this.opsSessionId, current=epoch;
      if(!sid) return;
      this.opsBrowserBusy=true; this.opsBrowserError=""; errorSource="action";
      try{
        const data=await request("POST",sid,action,{});
        if(current!==epoch) return;
        this.opsBrowser=data;
        const conn=data?.connection;
        if(awaitingPair && conn?.status==="active" && conn.id!==baselineId) clearPair(this);
      }catch(error){
        if(current===epoch) setError(this,error,"action");
      }finally{
        if(current===epoch) this.opsBrowserBusy=false;
      }
    },
    opsBrowserPause(){ return this.opsBrowserAction("pause"); },
    opsBrowserResume(){ return this.opsBrowserAction("resume"); },
    opsBrowserTakeover(){ return this.opsBrowserAction("takeover"); },
    opsBrowserRevoke(){ return this.opsBrowserAction("revoke"); },
    opsBrowserDisconnect(){ return this.opsBrowserAction("disconnect"); },
    opsBrowserTabs(){ return Array.isArray(this.opsBrowser?.tabs)?this.opsBrowser.tabs:[]; },
    opsBrowserTabTitle(tab){
      if(!tab) return "";
      const path=tab.url_path||"/";
      return (tab.title||tab.origin||"Tab")+" · "+(tab.origin||"")+(path && path!=="/"?path:"");
    },
    opsBrowserActive(){ return this.opsBrowser?.connection?.status==="active"; },
    opsBrowserPaused(){ return this.opsBrowser?.connection?.status==="paused"; },
    opsBrowserLive(){ return this.opsBrowserActive() && this.opsBrowser?.online===true; },
    opsBrowserRevoked(){ return this.opsBrowser?.connection?.status==="revoked"; },
    opsBrowserStatusText(){
      const conn=this.opsBrowser?.connection;
      if(!conn) return this.opsBrowserCode?"Waiting for Edge":"Not connected";
      if(conn.status==="active") return this.opsBrowser?.online?"Connected":"Extension offline";
      if(conn.status==="paused") return "Paused";
      if(conn.status==="disconnected") return "Disconnected";
      if(conn.status==="revoked") return "Revoked";
      return "Connecting";
    },
  };
}
