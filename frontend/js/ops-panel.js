function ipcOpsPanel(){
  let stream=null, previewUrl=null, captureVersion=0;
  const readPref=(key,fallback)=>{ try{ return JSON.parse(localStorage.getItem(key))??fallback; }catch{ return fallback; } };
  const writePref=(key,value)=>{ try{ localStorage.setItem(key,JSON.stringify(value)); }catch{} };
  const tabKey=id=>"ipc.tabs."+id;
  const base=id=>"/api/ops/sessions/"+encodeURIComponent(id)+"/workspace";
  return {
    ...(typeof ipcOpsBrowser==="function"?ipcOpsBrowser():{}),
    opsSummary:null, opsDocuments:[], opsDocument:null, opsDocVersion:0,
    opsSidebar:true, opsSelection:0, opsPanel:"", opsWorkspaceId:null, opsProjectIds:[], opsActivity:[],
    opsWidth:Math.min(680,Math.max(310,Number(readPref("ipc.panelWidth",400))||400)),
    opsFiles:[], opsFileBusy:false, opsTabs:[], opsTab:"", opsPreview:null, opsPreviewSeq:0,
    opsWorkspaceNotice:"", opsSharing:false, opsPaused:false, opsLocalFiles:[], opsLocalSearch:"", opsFileVersion:0,
    opsShortcut(event){
      if(!this.showOps || event.repeat || !event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      const panel={Digit1:"summary",Digit2:"tabs"}[event.code];
      if(panel){ event.preventDefault(); this.toggleOpsPanel(panel); }
    },
  closeOps(){ this.dismissOpsCommand(); this.opsBrowserStop?.(); this.stopOpsShare(); this.clearOpsPreview(); this.opsLocalFiles=[]; this.opsPanel=""; this.showOps=false; },
    async toggleOpsPanel(which){
      this.opsPanel=this.opsPanel===which?"":which;
      if(this.opsPanel!=="tabs") this.opsBrowserStop?.();
      if(window.innerWidth<=760) this.opsSidebar=false;
      if(this.opsPanel) await Promise.all([this.refreshOpsFiles(),this.loadOpsSummary()]);
    },
    resizeOpsPanel(event){
      const handle=event.currentTarget;
      handle.setPointerCapture(event.pointerId);
      const start=event.clientX, width=handle.parentElement.getBoundingClientRect().width;
      handle.onpointermove=e=>{this.opsWidth=Math.max(310,Math.min(680,width+start-e.clientX));};
      handle.onlostpointercapture=()=>{handle.onpointermove=null; writePref("ipc.panelWidth",this.opsWidth);};
    },
    async renameOpsSession(session){
      const title=prompt("Rename conversation",session.title)?.trim();
      if(!title || title===session.title) return;
      if(title.length>80){ this.flash("Use a title of up to 80 characters"); return; }
      const updated=await this.api("PATCH","/api/ops/sessions/"+encodeURIComponent(session.id),{title});
      session.title=updated.title;
    },
    opsShortTitle(value){
      return String(value||"New conversation").replace(/https?:\/\/[^\s<>]+/gi,link=>{
        try{ return new URL(link).hostname; }catch{return "Link";}
      });
    },
    renderOpsDocument(text){
      return DOMPurify.sanitize(this.renderMarkdown(text||""),{
        FORBID_TAGS:["img","picture","audio","video","source","svg","style","iframe","form","input"],
        FORBID_ATTR:["src","srcset","style","href","id","name"],ALLOW_DATA_ATTR:false
      });
    },
    async loadOpsSummary(){
      const session=this.opsSessionId, seq=this.opsSelection;
      if(this.opsPanel!=="summary" || !session) return;
      const data=await this.api("GET","/api/ops/sessions/"+encodeURIComponent(session)+"/summary");
      if(session===this.opsSessionId && seq===this.opsSelection) this.opsSummary=data;
    },
    async loadOpsDocs(){
      const version=++this.opsDocVersion;
      const data=await this.api("GET","/api/ops/platform-skills");
      if(version===this.opsDocVersion) this.opsDocuments=data.skills;
    },
    async showOpsDocs(){
      if(window.innerWidth<=760) this.opsSidebar=false;
      await this.openOpsTab("docs");
    },
    opsExcerpt(role){
      const entry=this.opsMessages.slice().reverse().find(m=>m.role===role && m.content);
      const summary=role==="user"?this.opsSummary?.latest_request:this.opsSummary?.latest_reply;
      const text=String(entry?.content||summary||"").replace(/\s+/g," ").trim();
      return text.length>400?text.slice(0,399)+"…":text;
    },
    opsPending(){ return (this.pendingQuestions||[]).filter(q=>!q.status||q.status==="pending"); },
    opsProjects(){return this.opsProjectIds.map(id=>this.projects.find(p=>p.id===id)||{id});},
    opsRecentEvents(){return this.opsActivity.filter(e=>e.label && !["thinking","delta"].includes(e.kind)).slice(-50).reverse();},
    resetOpsPanel(id){
      this.stopOpsShare(); this.clearOpsPreview(); ++this.opsFileVersion;
      this.opsBrowserReset?.();
      this.opsSummary=null; this.opsDocument=null; this.opsWorkspaceId=id; this.opsWorkspaceNotice=""; this.opsFiles=[]; this.opsActivity=[]; this.opsProjectIds=[];
      this.opsLocalFiles=[]; this.opsLocalSearch=""; this.pendingQuestions=[];
      const saved=id?readPref(tabKey(id),{}):{};
      this.opsTabs=Array.isArray(saved.tabs)?saved.tabs.filter(t=>typeof t==="string" && t!=="browser"):[];
      this.opsTab=this.opsTabs.includes(saved.current)?saved.current:"";
    },
    saveOpsTabs(){
      if(this.opsWorkspaceId) writePref(tabKey(this.opsWorkspaceId),{tabs:this.opsTabs.filter(t=>t!=="browser"),current:this.opsTab});
    },
    forgetOpsTabs(id){try{localStorage.removeItem(tabKey(id)); sessionStorage.removeItem("ipc.composer."+id);}catch{}},
    opsTabTitle(key){
      if(key==="activity") return "Activity";
      if(key==="docs") return "Skill docs";
      if(key.startsWith("doc:")) return this.opsDocuments.find(d=>d.id===key.slice(4))?.name||key.slice(4);
      if(key==="browser") return "Shared tab";
      if(key==="edge") return "Edge browser";
      if(key.startsWith("project:")) return this.opsProjects().find(p=>p.id===key.slice(8))?.title||key.slice(8);
      return this.opsFiles.find(f=>f.id===key)?.name||"File";
    },
    async openOpsTab(key){
      this.opsPanel="tabs";
      if(key!=="edge") this.opsBrowserStop?.();
      if(key && !this.opsTabs.includes(key)) this.opsTabs.push(key);
      this.opsTab=key; this.saveOpsTabs(); this.clearOpsPreview(); this.opsDocument=null;
      this.$nextTick(()=>this.$refs?.opsTabbar?.querySelector(".ops-tab-selected")?.scrollIntoView({block:"nearest",inline:"nearest"}));
      if(key==="docs") return this.loadOpsDocs();
      if(key.startsWith("doc:")){
        const seq=this.opsPreviewSeq;
        try{
          const doc=await this.api("GET","/api/ops/platform-skills/"+encodeURIComponent(key.slice(4)));
          if(seq===this.opsPreviewSeq) this.opsDocument=doc;
        }catch{ if(seq===this.opsPreviewSeq) this.closeOpsTab(key); }
        return;
      }
      if(key==="browser" && stream) this.$nextTick(()=>{this.$refs.opsVideo.srcObject=stream;});
      if(key==="edge") return this.opsBrowserStart?.();
      const file=this.opsFiles.find(f=>f.id===key);
      if(file) await this.previewOpsFile(file);
    },
    closeOpsTab(key,others=false){
      const i=this.opsTabs.indexOf(key), active=key===this.opsTab;
      if(others?key!=="browser":key==="browser") this.stopOpsShare();
      if(others?key!=="edge":key==="edge") this.opsBrowserStop?.();
      this.opsTabs=others?[key]:this.opsTabs.filter(t=>t!==key);
      this.saveOpsTabs();
      if(others || active) return this.openOpsTab(this.opsTabs[Math.max(0,i-1)]||this.opsTabs[0]||"");
    },
    async refreshOpsFiles(){
      const session=this.opsSessionId, version=++this.opsFileVersion;
      if(!session) return;
      let files=[];
      try{
        const data=await this.api("GET",base(session)); files=data.files;
      }catch(error){
        if(session!==this.opsSessionId || version!==this.opsFileVersion) return;
        this.opsWorkspaceNotice=error.message; this.opsFiles=[]; this.clearOpsPreview();
        this.opsTabs=this.opsTabs.filter(t=>!t.startsWith("file_"));
        if(this.opsTab.startsWith("file_")) this.opsTab="";
        return;
      }
      if(session!==this.opsSessionId || version!==this.opsFileVersion) return;
      this.opsWorkspaceNotice=""; this.opsFiles=files;
      const valid=new Set(["activity","docs",...this.opsProjectIds.map(id=>"project:"+id),...files.map(f=>f.id)]);
      valid.add("edge");
      if(this.opsSharing) valid.add("browser");
      for(const t of this.opsTabs) if(/^doc:[a-zA-Z0-9_-]{1,64}$/.test(t)) valid.add(t);
      this.opsTabs=this.opsTabs.filter(t=>valid.has(t));
      if(!valid.has(this.opsTab)){this.opsTab=""; this.clearOpsPreview();}
      if(this.opsPanel==="tabs" && this.opsTab && !this.opsPreview) await this.openOpsTab(this.opsTab);
    },
    async ensureOpsWorkspace(){
      if(this.opsSessionId) return this.opsSessionId;
      if(this.opsBusy) throw new Error("Wait for the new conversation to open");
      const request=this.opsSelection;
      const session=await this.api("POST","/api/ops/sessions");
      if(request!==this.opsSelection || this.opsSessionId) throw new Error("Conversation changed");
      this.opsSessionId=session.id; this.opsSessions.unshift(session);
      this.opsWorkspaceId=session.id;
      return session.id;
    },
    opsFileUrl(id){return base(this.opsSessionId)+"/"+encodeURIComponent(id);},
    async importOpsFiles(files){
      if(!files.length || this.opsFileBusy) return;
      if(files.length>20){this.flash("Choose up to 20 files at a time"); return;}
      this.opsFileBusy=true;
      let session, last;
      try{
        session=await this.ensureOpsWorkspace();
        for(const file of files){
          if(session!==this.opsSessionId) break;
          const body=new FormData(); body.append("file",file,file.name);
          const response=await fetch(base(session),{method:"POST",body,credentials:"same-origin"});
          const result=await response.json();
          if(!response.ok) throw new Error(result.detail||"File import failed");
          last=result.id;
        }
      }catch(error){ this.flash(error.message||"File import failed"); }
      finally{
        this.opsFileBusy=false;
        if(session && session===this.opsSessionId){
          await this.refreshOpsFiles();
          if(last && this.showOps && session===this.opsSessionId) await this.openOpsTab(last);
        }
      }
    },
    pickOpsFiles(event){ const files=Array.from(event.target.files); event.target.value=""; return this.importOpsFiles(files); },
    chooseOpsDirectory(event){
      this.opsLocalFiles=Array.from(event.target.files).filter(f=>!f.webkitRelativePath.split("/").some(p=>p.startsWith(".")));
      event.target.value=""; this.opsLocalSearch="";
    },
    matchingOpsFiles(){
      const q=this.opsLocalSearch.replaceAll("\\","/").toLowerCase();
      return this.opsLocalFiles.filter(f=>f.webkitRelativePath.toLowerCase().includes(q)).slice(0,50);
    },
    async removeOpsFile(file){
      if(!confirm("Remove “"+file.name+"” from this workspace?")) return;
      const id=this.opsSessionId;
      await this.api("DELETE",this.opsFileUrl(file.id));
      if(id!==this.opsSessionId) return;
      if(this.opsTabs.includes(file.id)) await this.closeOpsTab(file.id);
      await this.refreshOpsFiles();
    },
    clearOpsPreview(){
      ++this.opsPreviewSeq;
      if(previewUrl) URL.revokeObjectURL(previewUrl);
      previewUrl=null; this.opsPreview=null;
    },
    async previewOpsFile(file){
      const seq=this.opsPreviewSeq;
      const type=file.name.split(".").pop().toLowerCase();
      const image=["png","jpg","jpeg","webp","gif"].includes(type);
      this.opsPreview={file,notice:"Loading…"};
      if(!image && file.size>1024*1024){this.opsPreview.notice="Download to view this file";return;}
      try{
        const r=await fetch(this.opsFileUrl(file.id),{credentials:"same-origin"});
        if(!r.ok) throw new Error();
        const bytes=await r.arrayBuffer();
        if(seq!==this.opsPreviewSeq) return;
        if(image){
          previewUrl=URL.createObjectURL(new Blob([bytes],{type:"image/"+(type==="jpg"?"jpeg":type)}));
          this.opsPreview={file,image:previewUrl};
        }else{
          let text=new TextDecoder("utf-8",{fatal:true}).decode(bytes);
          if(text.includes("\0")) throw new Error();
          if(type==="json"){try{text=JSON.stringify(JSON.parse(text),null,2);}catch{}}
          this.opsPreview={file,text,markdown:["md","markdown"].includes(type)};
        }
      }catch{ if(seq===this.opsPreviewSeq) this.opsPreview={file,notice:"Preview unavailable"}; }
    },
    async shareOpsTab(){
      if(!navigator.mediaDevices?.getDisplayMedia){this.flash("Tab sharing requires HTTPS or localhost");return;}
      this.stopOpsShare(); const version=captureVersion;
      try{
        const media=await navigator.mediaDevices.getDisplayMedia({video:{displaySurface:"browser"},audio:false,selfBrowserSurface:"exclude",monitorTypeSurfaces:"exclude"});
        const track=media.getVideoTracks()[0];
        if(version!==captureVersion || track?.getSettings().displaySurface!=="browser"){
          media.getTracks().forEach(t=>t.stop()); if(version===captureVersion) this.flash("Choose a browser tab"); return;
        }
        stream=media; this.opsSharing=true;
        track.onended=()=>{if(version===captureVersion) this.closeOpsTab("browser");};
        await this.openOpsTab("browser");
      }catch(error){if(error.name!=="NotAllowedError") this.flash("Tab sharing unavailable");}
    },
    pauseOpsShare(){if(stream){this.opsPaused=!this.opsPaused;stream.getVideoTracks()[0].enabled=!this.opsPaused;}},
    stopOpsShare(){
      ++captureVersion;
      if(stream) stream.getTracks().forEach(track=>track.stop());
      stream=null; this.opsSharing=false; this.opsPaused=false;
      if(this.$refs?.opsVideo) this.$refs.opsVideo.srcObject=null;
      this.opsTabs=this.opsTabs.filter(t=>t!=="browser");
      if(this.opsTab==="browser") this.opsTab="";
    },
  };
}
