function ipcApp() {
    return {
      ...pentestWorkspace(),
      projects: [], selectedId: null, current: null, broadcasts: [],
      reviewId: null, reviewData: null, reviewPages: {}, reviewError: '', reviewRequest: 0,
      closeReview(){ this.reviewRequest++; this.reviewId=null; this.reviewData=null; this.reviewPages={}; this.reviewError=''; },
      async openReview(){
        this.closeReview(); const id=this.selectedId, request=this.reviewRequest;
        this.reviewId=id;
        for(const bucket of ['events','unknown_time']) this.reviewPages[bucket]={items:[],history:[null],next:null,loaded:false,busy:false,error:''};
        try { const data=await this.api('GET','/projects/'+encodeURIComponent(id)+'/review?view=summary');
          if(request===this.reviewRequest && this.selectedId===id) this.reviewData=data;
        } catch(error){ if(request===this.reviewRequest) this.reviewError=String(error.message); }
      },
      async reviewEvents(bucket, step=0){
        const page=this.reviewPages[bucket], request=this.reviewRequest, id=this.reviewId;
        if(!page || page.busy || (!step && page.loaded) || (step>0 && !page.next) || (step<0 && page.history.length<2)) return;
        const history=step>0 ? [...page.history,page.next] : step<0 ? page.history.slice(0,-1) : page.history;
        const params=new URLSearchParams({bucket}); if(history.at(-1)) params.set('cursor',history.at(-1));
        page.busy=true; page.error='';
        try {
          const data=await this.api('GET','/projects/'+encodeURIComponent(id)+'/review/events?'+params);
          if(request===this.reviewRequest && id===this.selectedId) Object.assign(page,{items:data.items,next:data.next_cursor,history,loaded:true});
        } catch(error){ page.error=String(error.message); } finally {page.busy=false;}
      },
      reviewLabel(key){ return ({supported:'证据支持',contradicted:'存在反证',insufficient:'证据不足',not_applicable:'不适用',
        missing_goal_edge:'缺少目标边',missing_matching_local_confirmation:'缺少匹配的本地确认',
        missing_matching_platform_receipt:'缺少匹配的独立平台裁决',partial_receipt:'只有部分目标通过的回执',
        matching_rejection:'同一候选存在拒绝裁决',missing_goal_proof:'目标证明缺失或无效',
        missing_finding:'缺少发现记录',finding_not_confirmed:'发现尚未确认',finding_rejected:'发现已被否决',
        missing_finding_evidence:'缺少发现依据',missing_evidence_record:'缺少有效证据记录',
        invalid_proof_references:'证明引用不完整',generation_mismatch:'证据不属于同一实例版本',
        unknown_policy:'未知验收策略',no_required_goals:'没有已定义的必需目标',
        platform_receipt:'平台裁决',platform_confirmation_recorded:'本地记录的平台确认',local_confirmation:'本地确认',
        missing_platform_confirmation_record:'没有匹配的本地平台确认记录',
        missing_local_confirmation:'缺少本地确认',rejected_candidates_only:'只有被拒绝的候选',
        missing_operator_verdict:'缺少人工裁决',operator_rejected:'人工裁决已否决',
        unknown_item_kind:'未知的验收项类型',no_required_items:'没有必需的验收项'})[key] || key; },
      categories: ["pwn","reverse","crypto","web","misc","ai","osint","pentest","web+pwn"],
      sidebarOpen: true, sideTab: "detail", logEnabled: true, logSearch: "", logEntries: [], llmEntries: [], replayEvents: [],
      showNewProject: false, showIPC: false, showMemory: false, showAddMem: false, showWP: false,
      showGlobalLogs: false, showGlobalWP: false, showOps: false,
      _appStarted: false, appError:"", _startEpoch:0, _retryTimer:null, _retries:0, _toastTimer:null,
      np: { title:"", category:"web", origin:"", goal:"", hints:[{content:""}] },
      newHint: { content:"", creator:"human" },
      nm: { category:"knowledge", title:"", content:"", tags:"" },
      cfg: null, opsCfg: null, health: {}, memories: [], wpText: "", toast: "",
      wpViewMode: "preview", wpSource: "global", wpProjectId: null, wpEtag: "", wpUpdatedAt: "",
      wpLiveStatus: "offline", wpEventSource: null, wpPollTimer: null, wpReconnectTimer: null,
      wpRetryCount: 0, wpPollToken: 0, wpUpdatedFlash: false, wpFlashTimer: null,
      wpLoading: false, wpError: "", wpNotice: "",
      _removedMembers: [],
      memoryTab: "catalog", catalogTree: [], catalogOpen: {}, selectedCatalog: null,
      globalLogs: [], selectedLogProjectId: null, globalLogKind: "project_log", completedWPs: [], selectedCompletedWPId: null,
      globalLogEntries: [], globalLogLoading: false, globalLogToken: 0, logCompetitionFilterId: "", _ticking: false, _loadingLog: false,
      opsBusy: false, opsStreaming: false, opsInterrupting: false, opsUploading: false, opsCompacting: false, opsRunId: null, opsNextCalls: [], opsSessions: [], opsSessionId: null, opsMessages: [], opsInput: "", opsAttachments: [], opsAtBottom: true,
      opsAnswer: "", opsReasoning: "", opsReasoningOpen: false, opsToolNames: [], opsToolsOpen: false,
      opsError: "", opsRetryMessage: null, opsRunStartedAt: 0, projectPhaseErrorOpen: false,
      opsWorkflows: [], opsWorkflowId: null, workflowTokens: {}, workflowTemplates: [],
      opsConfirmInput: "", opsResult: null,
      opsWorkflowBusy: false, opsConfirmError: "",
      opsStartBusy: false, opsStartError: "",
      projectStatusFilter: [], projectFilterOpen: false,
      competitions: [], competitionFilterId: "", competitionFilterOpen: false,
      runs: [], showRuns: false, selectedRunId: null, runSnapshot: null, runsLoading: false, runControlBusy: false,
      competitionRun: null, wpEnabled: true,
      nowMs: Date.now(), selectedNode: null, cy: null, _poll: null, _clock: null,
      edgeFlowEnabled: true, ctfReducedMotion: false, ctfInspectorOpen: false, _flowFrame: null, _lastFlowAt: 0,

      async init() {
        if(!this._reviewWatchBound){ this._reviewWatchBound=true; this.$watch('selectedId',()=>this.closeReview()); }
        window._ipc = this;
        this.sidebarOpen = window.innerWidth >= 768;
        this.workspaceModes = [];
        this.workspaceMode = localStorage.getItem("ipc.workspace") === "pentest" ? "pentest" : "ctf";
        this.ctfReducedMotion=window.matchMedia?.("(prefers-reduced-motion: reduce)").matches || false;
        this.edgeFlowEnabled=!this.ctfReducedMotion;
        try{ this.wpViewMode = localStorage.getItem("ipc.wp.viewMode") === "source" ? "source" : "preview"; }catch(error){}
        this._onPageHide=event=>{ if(!event.persisted) this.destroy(); };
        window.addEventListener("pagehide",this._onPageHide);
        await this.startApp();
      },
      async startApp(){
        if(this._appStarted) return;
        clearTimeout(this._retryTimer);
        this._appStarted=true; this.appError="";
        const epoch=++this._startEpoch;
        try{
          const config=await this.api("GET","/config");
          if(epoch!==this._startEpoch) return;
          this.cfg=config; this.applyStartMode(config);
          await Promise.all([this.loadProjects(), this.loadCompetitions()]);
          if(epoch!==this._startEpoch) return;
          await Promise.allSettled([
            this.loadRuns(),this.loadBroadcasts(),
            this.api("GET","/logs/status").then(s=>{ this.logEnabled=s.enabled; }),
            this.api("GET","/wp/status").then(s=>{ this.wpEnabled=!!s.enabled; }),
          ]);
          if(epoch!==this._startEpoch) return;
          const first=this.workspaceProjects()[0];
          if(!this.selectedId && first) await this.openProject(first.id);
          if(epoch!==this._startEpoch) return;
          this._retries=0;
          this._clock=setInterval(()=>{ this.nowMs=Date.now(); },1000);
          this._poll=setInterval(()=>this.tick(),2500);
        }catch(error){
          if(epoch!==this._startEpoch) return;
          this._appStarted=false; this.appError=error.message||"Failed to load IPC";
          if(this._retries<3) this._retryTimer=setTimeout(()=>this.startApp(),1000*2**this._retries++);
        }
      },
      destroy(){
        if(this._onPageHide){ window.removeEventListener("pagehide",this._onPageHide); this._onPageHide=null; }
        this.closeReview();
        this.closeProjectWPLive();
        clearTimeout(this._toastTimer);
        if(this.cy){ this.cy.destroy(); this.cy=null; }
        this._startEpoch++; clearTimeout(this._retryTimer); this._retries=0; this.appError="";
        if(this._clock) clearInterval(this._clock);
        if(this._poll) clearInterval(this._poll);
        this.stopEdgeFlow();
        this._clock=null; this._poll=null; this._appStarted=false;
      },
      async tick() {
        if(this._ticking) return;
        if (typeof document !== "undefined" && document.hidden) return;
        this._ticking=true;
        this.nowMs = Date.now();
        try{
          await Promise.allSettled([this.loadProjects(),this.loadBroadcasts()]);
          const id=this.selectedId;
          if(id) await this.loadProject(id).then(changed=>{
            if(changed && this.selectedId===id) this.renderGraph(false);
          }).catch(()=>{});
          const jobs=[];
          if(this.selectedId && this.sideTab==='log') jobs.push(this.loadLog());
          if(this.showOps && this.opsRunId && !this.opsStreaming) jobs.push(this.pollOpsRun());
          if(this.showOps && this.opsSessionId) jobs.push(this.loadQuestions());
          await Promise.allSettled(jobs);
        }finally{ this._ticking=false; }
      },
      errorText(detail){
        if(Array.isArray(detail)) return detail.map(item=>this.errorText(item)).join("; ");
        if(!detail || typeof detail!=="object") return String(detail||"Request failed");
        const field=Array.isArray(detail.loc)?detail.loc.join(".")+": ":"";
        return field+(detail.message||detail.msg||JSON.stringify(detail));
      },
      async api(method, path, body, headers, meta) {
        const opt = { method, headers: Object.assign({}, headers||{}), credentials:"same-origin" };
        if (body !== undefined) { opt.headers["Content-Type"]="application/json"; opt.body=JSON.stringify(body); }
        const r = await fetch(path, opt);
        const stale=r.headers.get("X-IPC-Stale")==="1";
        if(stale) this.flash("数据库暂不可用，正在显示最近的快照");
        if(meta){ meta.etag=r.headers.get("etag")||""; meta.stale=stale; }
        if (r.status===304) return null;
        if (r.status===204) return null;
        const txt = await r.text();
        let data; try { data = txt ? JSON.parse(txt) : null; } catch(e){ data = txt; }
        if (!r.ok) {
          const detail=this.errorText(data?.detail||data?.message||("error "+r.status));
          this.flash(detail);
          throw Object.assign(new Error(detail),{status:r.status});
        }
        return data;
      },
      flash(m){ clearTimeout(this._toastTimer); this.toast=m; this._toastTimer=setTimeout(()=>this.toast="",2500); },
      countBy(s){ return this.projectStatusGroupCount(s); },
      get hasActive(){ return this.workspaceProjects().some(p=>!["solved","completed","stopped","timeout","infra_error","failed"].includes(p.status)); },
      statusColor(s){ return {running:"text-teal-600",created:"text-slate-500",flag_found:"text-emerald-600",
        solved:"text-emerald-700",completed:"text-emerald-700",timeout:"text-orange-600",infra_error:"text-rose-600",failed:"text-rose-600",
        stopped:"text-amber-600",active:"text-teal-600",done:"text-slate-500",paused:"text-amber-600",idle:"text-slate-400"}[s]||"text-slate-500"; },
      projectStatusBadgeClass(s){ return {running:"bg-teal-50 text-teal-700",created:"bg-slate-100 text-slate-600",
        flag_found:"bg-emerald-50 text-emerald-700",solved:"bg-emerald-100 text-emerald-800",completed:"bg-emerald-100 text-emerald-800",
        timeout:"bg-orange-50 text-orange-700",infra_error:"bg-rose-50 text-rose-700",failed:"bg-rose-50 text-rose-700",
        stopped:"bg-amber-50 text-amber-700"}[s]||"bg-slate-100 text-slate-600"; },
      formatTime(ts){ if(!ts) return ""; return new Date(ts).toLocaleTimeString([], {hour:"2-digit", minute:"2-digit", second:"2-digit"}); },
      parseTimestamp(ts){ const ms = Date.parse(ts || ""); return Number.isNaN(ms) ? null : ms; },
      formatDuration(ms){
        const totalSeconds = Math.max(0, Math.floor(ms / 1000));
        const hours = Math.floor(totalSeconds / 3600);
        const minutes = Math.floor((totalSeconds % 3600) / 60);
        const seconds = totalSeconds % 60;
        return [hours, minutes, seconds].map(v => String(v).padStart(2, "0")).join(":");
      },
      projectElapsed(project){
        const start = this.parseTimestamp(project?.created_at);
        if (start === null) return "--:--:--";
        const frozen = ["solved","completed","stopped","timeout","infra_error","failed"].includes(project.status) ? this.parseTimestamp(project.flag_verified_at||project.updated_at) : null;
        const end = frozen === null ? this.nowMs : frozen;
        return this.formatDuration(Math.max(0, end - start));
      },
      currentElapsed(){ return this.projectElapsed(this.current?.project); },

      ...ipcProjects(),
      ...ipcLogs(),
      ...ipcCtfGraph(),
      ...ipcWriteups(),
      ...ipcOpsChat(),
      ...ipcWorkflows(),
      ...ipcSettings(),
    };
}
