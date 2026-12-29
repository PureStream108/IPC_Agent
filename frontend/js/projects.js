function ipcProjects() {
  return {
      detailRequest: 0, detailStale:false, listRequest: 0, deletingId: null,
      hintDrafts: new Map(), savingHints: new Set(),
      projectReady(){ return !!this.selectedId && !this.detailStale && this.current?.project?.id===this.selectedId; },
      creatingProject: false, stoppingAll:false,
      projectRequest:null, uploadKeys:new WeakMap(),
      requestKey(){
        return Array.from(crypto.getRandomValues(new Uint32Array(4)),n=>n.toString(16).padStart(8,'0')).join('');
      },
      isActiveProject(p){return p?.status==='running'|| (!!p?.queued && ['created','stopped','parked'].includes(p.status));},
      canResumeProject(p){return !!p && !p.queued && ['parked','stopped','timeout','infra_error','failed'].includes(p.status);},
      pendingProject: null,
      pendingFiles: [],
      projectFormError: '',
      async loadProjects(){
        const token=++this.listRequest;
        const list = await this.api("GET","/projects");
        if(token!==this.listRequest) return;
        this.projects = [...list].sort((a, b) =>
          (this.projectStatusRank(a.status) - this.projectStatusRank(b.status))
          || String(b.id).localeCompare(String(a.id), "en", {numeric:true}));
      },
      projectStatusGroups: [
        {key:"solved", label:"Solved"},
        {key:"running", label:"Running"},
        {key:"created", label:"Created"},
        {key:"pending", label:"待复核"},
        {key:"stopped", label:"Stopped"},
      ],
      projectStatusGroup(status){
        if(["solved","completed"].includes(status)) return "solved";
        if(status==="running") return "running";
        if(status==="flag_found") return "pending";
        if(status==="created") return "created";
        return "stopped";
      },
      projectStatusRank(status){
        const order={solved:0, running:1, created:2, pending:3, stopped:4};
        return order[this.projectStatusGroup(status)] ?? 3;
      },
      projectStatusGroupCount(key){
        return this.workspaceProjects().filter(project=>this.projectStatusGroup(project.status)===key).length;
      },
      toggleProjectStatusFilter(key){
        this.projectStatusFilter=this.projectStatusFilter.includes(key)
          ? this.projectStatusFilter.filter(item=>item!==key)
          : [...this.projectStatusFilter,key];
      },
      filteredProjects(){
        const base=this.workspaceProjects();
        if(!this.projectStatusFilter.length) return base;
        return base.filter(project=>
          this.projectStatusFilter.includes(this.projectStatusGroup(project.status)));
      },
      async loadBroadcasts(){ this.broadcasts = await this.api("GET","/broadcasts"); },
      async loadProject(id){
        const request = ++this.detailRequest;
        const headers = (this._detailEtag && this._detailEtagId===id) ? {"If-None-Match": this._detailEtag} : undefined;
        const meta={};
        let detail;
        try{ detail=await this.api("GET","/projects/"+encodeURIComponent(id), undefined, headers, meta); }
        catch(error){
          if(request!==this.detailRequest || id!==this.selectedId) return false;
          if(error.status===404){ this.resetSelection(null); return false; }
          this.detailStale=true;
          throw error;
        }
        if(id !== this.selectedId || request !== this.detailRequest) return false;
        this.detailStale=!!meta.stale;
        if(detail){
          this._detailEtag = meta.etag || ""; this._detailEtagId = id;
          this.current = detail;
        }
        if(this.current && this.current.project.category === "pentest") await this.loadPentest(id);
        return !!detail && request === this.detailRequest && id === this.selectedId;
      },
      foundationPanels(){
        const panel = renderFoundationPanel(this.current);
        return panel ? [panel] : [];
      },
      projectMembers(){ return this.current && Array.isArray(this.current.members) ? this.current.members : []; },
      projectAttachments(){ return this.current && Array.isArray(this.current.attachments) ? this.current.attachments : []; },
      resetSelection(id){
        if(this.selectedId && this.newHint) this.hintDrafts.set(this.selectedId,this.newHint);
        this.newHint=this.hintDrafts.get(id)||{content:"",creator:"human"};
        this.detailRequest++; this.current=null; this.detailStale=false; this.logRequest++; this._loadingLog=null;
        if(this.showWP && this.wpSource==="project" && this.wpProjectId!==id) this.closeProjectWP();
        this._detailEtag=""; this._detailEtagId=null;
        this.selectedId=id; this.selectedNode=null; this.ctfInspectorOpen=false; this.pentestSelected=null; this.pentestBoard=null; this.pentestGraph=null; this.pentestRequest++; this.pentestInspectorOpen=false; this.sideTab=this.workspaceMode==='pentest' ? 'pentest' : 'detail';
        this.stopEdgeFlow(); if(this.cy){ this.cy.destroy(); this.cy=null; }
        this.logEntries=[]; this.llmEntries=[]; this.replayEvents=[];
      },
      async openProject(id){
        this.resetSelection(id);
        if(!await this.loadProject(id)) return;
        this.$nextTick(()=>{
          if(id===this.selectedId && this.workspaceMode!=="pentest") this.renderGraph(true);
        });
      },
      closeProjectForm(){
        this.showNewProject=false;
        this.pendingProject=null; this.projectRequest=null; this.pendingFiles=[]; this.projectFormError='';
        this.$refs.npfile.value='';
        this.np={title:'',category:'web',origin:'',goal:'',hints:[{content:''}]};
      },
      async createProject(){
        if(this.creatingProject) return;
        this.creatingProject=true;
        this.projectFormError='';
        try {
          await this.submitProjectForm();
        } catch(error) {
          this.projectFormError=String(error.message || error);
          if(!this.showNewProject) this.flash(this.projectFormError);
        } finally { this.creatingProject=false; }
      },
      async submitProjectForm(){
        const body={title:this.np.title,category:this.np.category,origin:this.np.origin,goal:this.np.goal,
          hints:this.np.hints.filter(h=>h.content.trim()).map(h=>({content:h.content,creator:"human"}))};
        if(body.category === "pentest") body.pentest = {scope: this.np.origin,
          constraints: this.pentestConstraints.split("\n").map(s=>s.trim()).filter(Boolean),
          goals: this.pentestGoals.split("\n").map(s=>s.trim()).filter(Boolean)};
        if(!this.pendingProject){
          const payload=JSON.stringify(body);
          if(this.projectRequest?.payload!==payload) this.projectRequest={payload,key:this.requestKey()};
          const created=await this.api('POST','/projects',body,{'Idempotency-Key':this.projectRequest.key});
          this.pendingProject=created.project;
          this.pendingFiles=Array.from(this.$refs.npfile.files);
        }
        const project=this.pendingProject, failures=[], messages=[];
        for(const file of this.pendingFiles){
          const fd=new FormData(); fd.append('file',file);
          try {
            if(!this.uploadKeys.has(file)) this.uploadKeys.set(file,this.requestKey());
            const response=await fetch('/projects/'+project.id+'/attachments',{
              method:'POST',body:fd,headers:{'Idempotency-Key':this.uploadKeys.get(file)}
            });
            if(!response.ok){
              const error=await response.json().catch(()=>null);
              throw new Error(error?.detail || 'HTTP '+response.status);
            }
          } catch(error){
            failures.push(file); messages.push(file.name+': '+error.message);
          }
        }
        this.pendingFiles=failures;
        if(failures.length){
          this.projectFormError='Project '+project.id+' created. Upload failed: '+messages.join('; ');
          this.$refs.npfile.value='';
          return;
        }
        this.closeProjectForm();
        await this.loadProjects();
        const mode = project.category === "pentest" ? "pentest" : "ctf";
        if(this.workspaceMode !== mode) await this.switchWorkspace(mode);
        await this.openProject(project.id);
      },
      async addHint(){
        const id=this.selectedId, draft=this.newHint;
        if(!this.projectReady() || this.savingHints.has(id)) return;
        const initialCreator=draft.creator, text=draft.content, content=text.trim(), creator=(draft.creator||"human").trim()||"human";
        if(!content) return;
        this.savingHints.add(id);
        try{
          await this.api("POST","/projects/"+encodeURIComponent(id)+"/hints",{content,creator});
          if(draft.content===text && draft.creator===initialCreator) draft.content="";
          if(this.selectedId===id){ await this.loadProject(id); this.flash("hint recorded"); }
        }finally{ this.savingHints.delete(id); }
      },
      async startSolve(){ const r=await this.api("POST","/projects/"+this.selectedId+"/start"); this.flash("IPC queued: "+(r.phase||r.status)); await this.loadProject(this.selectedId); this.renderGraph(); },
      async resumeSolve(){ const r=await this.api("POST","/projects/"+this.selectedId+"/resume"); this.flash("IPC queued: "+(r.phase||r.status)); await this.loadProject(this.selectedId); this.renderGraph(); },
      async stopSolve(){ await this.api("POST","/projects/"+this.selectedId+"/stop"); await this.loadProject(this.selectedId); },
      async stopAll(){
        const active=this.workspaceProjects().filter(p=>this.isActiveProject(p));
        if(this.stoppingAll || !active.length || !confirm('Stop active projects in this workspace?')) return;
        this.stoppingAll=true;
        const failed=[];
        try{
          for(const {id} of active){
            try{ await this.api('POST','/projects/'+encodeURIComponent(id)+'/stop'); }
            catch{ failed.push(id); }
          }
        }finally{
          await Promise.allSettled([this.loadProjects(),this.selectedId && this.loadProject(this.selectedId)]);
          this.stoppingAll=false;
          if(failed.length) this.flash('未停止：'+failed.join(', '));
        }
      },
      async deleteProject(){
        if(!this.projectReady() || this.deletingId) return;
        const id=this.selectedId, name=this.current.project.title;
        if(!confirm("Delete project “"+name+"” ("+id+")?")) return;
        this.deletingId=id;
        try{
          const result=await this.api("DELETE","/projects/"+encodeURIComponent(id));
          if(result?.cleanup_pending) this.flash('Project deleted. File cleanup pending.');
          if(this.selectedId===id) this.resetSelection(null);
          this.hintDrafts.delete(id);
          await this.loadProjects();
        }finally{ this.deletingId=null; }
      },
  };
}
