function ipcProjects() {
  return {
      detailRequest: 0, detailStale:false, listRequest: 0, deletingId: null,
      hintDrafts: new Map(), savingHints: new Set(),
      projectReady(){ return !!this.selectedId && !this.detailStale && this.current?.project?.id===this.selectedId; },
      creatingProject: false,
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
        return this.competitionProjects().filter(project=>this.projectStatusGroup(project.status)===key).length;
      },
      toggleProjectStatusFilter(key){
        this.projectStatusFilter=this.projectStatusFilter.includes(key)
          ? this.projectStatusFilter.filter(item=>item!==key)
          : [...this.projectStatusFilter,key];
      },
      async loadCompetitions(){
        try{
          const data=await this.api("GET","/projects/competitions");
          this.competitions=data.competitions||[];
        }catch(error){ this.competitions=[]; }
        if(this.competitionFilterId && !this.competitions.some(item=>item.id===this.competitionFilterId)){
          this.competitionFilterId="";
        }
      },
      selectCompetitionFilter(id){
        this.competitionFilterId=this.competitionFilterId===id ? "" : id;
        this.competitionFilterOpen=false;
      },
      clearCompetitionFilter(){ this.competitionFilterId=""; this.competitionFilterOpen=false; },
      competitionProjects(){
        if(!this.competitionFilterId) return this.workspaceProjects();
        const group=this.competitions.find(item=>item.id===this.competitionFilterId);
        const ids=new Set(group?.project_ids||[]);
        return this.workspaceProjects().filter(project=>ids.has(project.id));
      },
      competitionProjectCount(item){
        const ids=new Set(item?.project_ids||[]);
        return this.workspaceProjects().filter(project=>ids.has(project.id)).length;
      },
      visibleCompetitions(){
        return this.competitions.filter(item=>this.competitionProjectCount(item)>0);
      },
      competitionFilterLabel(){
        const group=this.competitions.find(item=>item.id===this.competitionFilterId);
        return group?.label || "";
      },
      filteredProjects(){
        const base=this.competitionProjects();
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
          if(error.status===404 || !this.current){ this.resetSelection(null); return false; }
          throw error;
        }
        if(id !== this.selectedId || request !== this.detailRequest) return false;
        if(detail){
          this._detailEtag = meta.etag || ""; this._detailEtagId = id;
          this.detailStale=!!meta.stale;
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
        this.detailRequest++; this.current=null;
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
        this.pendingProject=null; this.pendingFiles=[]; this.projectFormError='';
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
          const created=await this.api('POST','/projects',body);
          this.pendingProject=created.project;
          this.pendingFiles=Array.from(this.$refs.npfile.files);
        }
        const project=this.pendingProject, failures=[], messages=[];
        for(const file of this.pendingFiles){
          const fd=new FormData(); fd.append('file',file);
          try {
            const response=await fetch('/projects/'+project.id+'/attachments',{method:'POST',body:fd});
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
        const text=draft.content, content=text.trim(), creator=(draft.creator||"human").trim()||"human";
        if(!content) return;
        this.savingHints.add(id);
        try{
          await this.api("POST","/projects/"+encodeURIComponent(id)+"/hints",{content,creator});
          if(draft.content===text) draft.content="";
          if(this.selectedId===id){ await this.loadProject(id); this.flash("hint recorded"); }
        }finally{ this.savingHints.delete(id); }
      },
      async startSolve(){ const r=await this.api("POST","/projects/"+this.selectedId+"/start"); this.flash("IPC queued: "+(r.phase||r.status)); await this.loadProject(this.selectedId); this.renderGraph(); },
      async resumeSolve(){ const r=await this.api("POST","/projects/"+this.selectedId+"/resume"); this.flash("IPC queued: "+(r.phase||r.status)); await this.loadProject(this.selectedId); this.renderGraph(); },
      async stopSolve(){ await this.api("POST","/projects/"+this.selectedId+"/stop"); await this.loadProject(this.selectedId); },
      async stopAll(){
        await this.loadRuns();
        const run=this.activeRun();
        if(this.workspaceMode!=="pentest" && run){
          if(!confirm("Stop run "+run.id+"? Assignments are released and instances are stopped.")) return;
          await this.api("POST","/api/runs/"+encodeURIComponent(run.id)+"/stop",{revision:run.revision});
          await Promise.all([this.loadProjects(),this.loadRuns()]);
          return;
        }
        const active = this.workspaceProjects().filter(p=>!["solved","completed","stopped","timeout","infra_error","failed"].includes(p.status));
        for(const project of active) await this.api("POST","/projects/"+project.id+"/stop");
        await this.loadProjects();
      },
      async loadRuns(){
        try{ const data=await this.api("GET","/api/runs?limit=50"); this.runs=data.runs||[]; }
        catch(error){ this.runs=[]; }
      },
      async openRuns(){
        this.showRuns=true;
        await this.loadRuns();
        if(!this.runs.some(item=>item.id===this.selectedRunId)) this.selectedRunId=this.runs[0]?.id||null;
        if(this.selectedRunId) await this.selectRun(this.selectedRunId);
        else this.runSnapshot=null;
      },
      async selectRun(runId){
        if(!runId) return;
        this.selectedRunId=runId;
        try{ this.runSnapshot=await this.api("GET","/api/runs/"+encodeURIComponent(runId)); }
        catch(error){ this.runSnapshot=null; }
      },
      async runControl(action){
        const run=this.runSnapshot?.run; if(!run||this.runControlBusy) return;
        if(action==="stop" && !confirm("Stop run "+run.id+"? Assignments are released and instances are stopped.")) return;
        this.runControlBusy=true;
        try{
          await this.api("POST","/api/runs/"+encodeURIComponent(run.id)+"/"+action,{revision:run.revision});
          await this.loadRuns();
          await this.selectRun(run.id);
          await Promise.all([this.loadProjects(),this.loadCompetitions()]);
        }catch(error){}
        finally{ this.runControlBusy=false; }
      },
      runStatusClass(status){ return {running:"bg-teal-50 text-teal-700",paused:"bg-amber-50 text-amber-700",blocked:"bg-rose-50 text-rose-700",stopped:"bg-slate-100 text-slate-600",finished:"bg-emerald-50 text-emerald-700",draining:"bg-sky-50 text-sky-700"}[status]||"bg-slate-100 text-slate-600"; },
      activeRun(){ return this.runs.find(item=>!["finished","stopped"].includes(item.status))||null; },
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
          await Promise.all([this.loadProjects(),this.loadCompetitions()]);
        }finally{ this.deletingId=null; }
      },
  };
}
