function ipcLogs() {
  return {
      savingLog:false, globalLogError:"", logCatalogToken:0, logLastSuccess:"",
      async toggleLog(){
        if(this.savingLog) return;
        this.savingLog=true;
        const enabled=this.logEnabled;
        try{ this.logEnabled=(await this.api("PUT","/logs/status",{enabled})).enabled; }
        catch(error){
          this.logEnabled=!enabled;
          try{ this.logEnabled=(await this.api("GET","/logs/status")).enabled; }catch{}
        }finally{ this.savingLog=false; }
      },
      async toggleWP(){
        try{
          await this.api("PUT","/wp/status",{enabled:this.wpEnabled});
          this.flash(this.wpEnabled ? "WP 已开启（立即生效）" : "WP 已关闭（立即生效）");
        }catch(error){ this.wpEnabled=!this.wpEnabled; }
      },
      async loadLog(){
        const id=this.selectedId;
        if(!id || this._loadingLog===id) return;
        this._loadingLog=id;
        try{
          const p=await this.api("GET","/logs/"+id+"?kind=project&limit=80");
          if(id!==this.selectedId) return;
          const l=await this.api("GET","/logs/"+id+"?kind=llm&limit=80");
          if(id!==this.selectedId) return;
          this.logEntries=p.entries||[]; this.llmEntries=l.entries||[];
          const replay=await this.api("GET","/projects/"+encodeURIComponent(id)+"/replay");
          if(id!==this.selectedId) return;
          this.replayEvents=Array.isArray(replay?.events)?replay.events:[];
        }finally{
          if(this._loadingLog===id) this._loadingLog=null;
        }
      },
      logSummary(e){ const k=Object.keys(e).filter(x=>!["ts","event","project_id"].includes(x)); return k.map(x=>x+"="+JSON.stringify(e[x])).join(" ").slice(0,160); },
      logEntryMember(entry){ return entry?.member || entry?.worker || entry?.agent || "unknown"; },
      async openGlobalLogs(){
        this.showGlobalLogs=true;
        await this.loadGlobalLogCatalog();
      },
      async refreshGlobalLogs(){
        await this.loadGlobalLogCatalog();
      },
      logCompetitionChoices(){
        return (this.competitions||[]).filter(item=>(item.project_ids||[]).length>0);
      },
      async logCompetitionFilterChanged(){
        this.globalLogs=[]; this.selectedLogProjectId=null; this.globalLogEntries=[];
        this._logCursor=null; this._logCursorKey=""; this.logLastSuccess="";
        await this.loadGlobalLogCatalog();
      },
      logRefreshFailed(){
        this.globalLogError="日志刷新失败"+(this.logLastSuccess?"，上次成功："+this.logLastSuccess:"");
      },
      async loadGlobalLogCatalog(){
        const token=++this.logCatalogToken, filter=this.logCompetitionFilterId;
        this.globalLogToken++; this.globalLogLoading=false;
        const query=filter ? "?competition_id="+encodeURIComponent(filter) : "";
        try{
          const r=await this.api("GET","/logs/projects"+query);
          if(token!==this.logCatalogToken || filter!==this.logCompetitionFilterId) return;
          const logs=r?.logs||[];
          this.globalLogs=logs;
          const still=logs.find(item=>item.project_id===this.selectedLogProjectId);
          this.selectedLogProjectId=(still||logs[0])?.project_id||null;
          if(!still || !this.logKindCount(still,this.globalLogKind)) this.globalLogKind=this.defaultLogKind(this.selectedLogProject());
          this.globalLogError="";
          await this.loadSelectedLogEntries();
        }catch(error){ if(token===this.logCatalogToken) this.logRefreshFailed(); }
      },
      defaultLogKind(item){
        if(!item) return "project_log";
        return this.logKinds().find(kind=>this.logKindCount(item,kind)>0)||"project_log";
      },
      async selectLogProject(projectId){
        if(this.selectedLogProjectId===projectId) return;
        this.selectedLogProjectId=projectId;
        this.globalLogKind=this.defaultLogKind(this.selectedLogProject());
        await this.loadSelectedLogEntries();
      },
      async selectLogKind(kind){
        if(this.globalLogKind===kind) return;
        this.globalLogKind=kind;
        await this.loadSelectedLogEntries();
      },
      async loadSelectedLogEntries(){
        const item=this.selectedLogProject();
        if(!item){ this.globalLogToken++; this.globalLogLoading=false; this.globalLogEntries=[]; this._logCursor=null; this._logCursorKey=""; return; }
        const token=++this.globalLogToken;
        this.globalLogLoading=true;
        const kind=String(this.globalLogKind).replace(/_log$/,"");
        const key=item.project_id+"|"+kind;
        if(this._logCursorKey!==key){ this.logLastSuccess=""; this.globalLogError=""; this._logCursorKey=key; this._logCursor=null; this.globalLogEntries=[]; }
        try{
          const params=new URLSearchParams({kind, limit:"400"});
          const cursor=this._logCursor;
          if(cursor){ params.set("after", String(cursor.offset)); if(cursor.fileId) params.set("file_id", cursor.fileId); if(cursor.fingerprint) params.set("fingerprint",cursor.fingerprint); }
          const r=await this.api("GET","/logs/"+encodeURIComponent(item.project_id)+"?"+params.toString());
          if(token!==this.globalLogToken) return;
          const incoming=r?.entries||[];
          const offset=typeof r?.next_offset==="number" ? r.next_offset : null;
          const fileId=r?.file_id||"";
          const stale=!!r?.reset || Boolean(cursor) && ((fileId && cursor.fileId && fileId!==cursor.fileId) || (offset!==null && offset<cursor.offset));
          let entries;
          if(!cursor || stale){ entries=incoming.slice(); this._logSeq=0; }
          else { entries=this.globalLogEntries.concat(incoming); }
          for(const entry of entries){ if(entry._k===undefined) entry._k=++this._logSeq; }
          if(entries.length>400) entries=entries.slice(-400);
          this.logLastSuccess=new Date().toLocaleTimeString(); this.globalLogError="";
          this.globalLogEntries=entries;
          this._logEpoch=(this._logEpoch||0)+1;
          this._logCursor = offset===null ? null : {offset, fileId, fingerprint:r?.fingerprint};
        }catch(error){
          if(token===this.globalLogToken) this.logRefreshFailed();
        }finally{
          if(token===this.globalLogToken) this.globalLogLoading=false;
        }
      },
      logKinds(){ return ["project_log","llm_log","tool_log","memory_log"]; },
      logKindCount(item, kind){ return item?.[kind]?.count ?? 0; },
      logEntryCount(item){ return item?.entry_count ?? 0; },
      selectedLogProject(){ return this.globalLogs.find(x=>x.project_id===this.selectedLogProjectId)||this.globalLogs[0]||null; },
      selectedProjectLogFilename(item){ return item?.[this.globalLogKind]?.filename || item?.project_log?.filename || ""; },
      selectedLogEntries(){
        const entries=this.globalLogEntries||[];
        const query=this.logSearch.trim().toLocaleLowerCase();
        const key=(this._logEpoch||0)+"|"+this.globalLogKind+"|"+entries.length+"|"+query;
        if(this._logViewCache && this._logViewCache.key===key) return this._logViewCache.value;
        const value = query ? entries.filter(entry=>[this.globalLogDetail(entry),entry.event,this.logEntryMember(entry)].join("\n").toLocaleLowerCase().includes(query)) : entries;
        this._logViewCache={key, value};
        return value;
      },
      selectedLogFilename(){ return this.selectedProjectLogFilename(this.selectedLogProject()); },
      globalLogDetail(entry){
        const parts=[];
        if(entry.thought) parts.push("thought="+entry.thought);
        if(entry.action) parts.push("action="+entry.action);
        if(entry.command) parts.push("command="+entry.command);
        if(entry.progress) parts.push("progress="+entry.progress);
        if(entry.description) parts.push("description="+entry.description);
        if(entry.query) parts.push("query="+entry.query);
        if(entry.stdout) parts.push("stdout="+entry.stdout);
        if(entry.stderr) parts.push("stderr="+entry.stderr);
        if(entry.error) parts.push("error="+entry.error);
        return (parts.join("\n\n") || this.logSummary(entry) || JSON.stringify(entry, null, 2)).trim();
      },
      async deriveLogs(){
        const id=this.logCompetitionFilterId;
        const query=id ? "?competition_id="+encodeURIComponent(id) : "";
        const r=await this.api("POST","/logs/derive"+query);
        this.flash("exported: "+r.dir);
      },
  };
}
