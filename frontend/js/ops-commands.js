function ipcOpsCommands(){
  const commands=[
    ["file","文件","","M8 12v-5a4 4 0 0 1 8 0v9a3 3 0 0 1-6 0V7m-5 2v7a7 7 0 0 0 14 0V8"],
    ["plan","计划","进入或退出计划模式","M11 20H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v4M7 8h7M7 12h3m3 8 1-4 6-6 3 3-6 6-4 1Z"],
    ["feedback","反馈","将反馈保存至会话工作区","M21 3 3 10l8 3 3 8L21 3Zm0 0L11 13"],
    ["permission","权限","切换默认权限或仅对话","M12 3 4 6v5c0 5 4 8 8 10 4-2 8-5 8-10V6l-8-3Zm0 5v5m0 3v.1"],
    ["model","模型","选择本次会话使用的模型","M19 6c0 4-14 4-14 0s14-4 14 0Zm0 0v6M5 6v11c0 2 5 3 8 3M5 11c0 2 5 3 8 3m5 0v7m-3.5-3.5h7"],
    ["export","下载日志","将当前会话内容导出为 ZIP","M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5"],
    ["acp","","查看上下文用量及压缩状态"],
    ["acp-cache","","查看提示缓存统计"],
    ["compact","压缩上下文","保留摘要，缩短当前上下文","M4 5l6 6m0-5v5H5m15 8-6-6m5 0h-5v5"],
    ["workspace","工作区","查看会话文件","M3 6h7l2 2h9v12H3Z"],
    ["summary","摘要","查看会话摘要","M5 6h14M5 12h14M5 18h8"],
    ["skills","技能","浏览平台文档","M4 4h16v16H4Zm8 0v16"],
  ].map(([key,label,detail,icon],i)=>({key,label,detail,icon,group:i<3?"添加":"指令"}));
  const storageKey=id=>"ipc.composer."+id;
  const defaults=()=>({model:"",plan:false,chatOnly:false});
  return {
    opsPopover:"", opsChoice:0, opsMatches:[], opsDraft:"", opsSaving:false,
    opsPrefs:defaults(), opsContext:null, opsContextSeq:0, opsContextLoading:false,
    opsOptions(){
      return {model:this.opsPrefs.model,mode:this.opsPrefs.plan?"plan":this.opsPrefs.chatOnly?"chat":"default"};
    },
    rememberOpsPrefs(){
      if(!this.opsSessionId) return;
      try{sessionStorage.setItem(storageKey(this.opsSessionId),JSON.stringify(this.opsPrefs));}catch{}
    },
    resetOpsCommands(id){
      ++this.opsContextSeq; this.opsContext=null; this.opsContextLoading=false;
      this.dismissOpsCommand(); this.opsPrefs=defaults();
      if(id) try{Object.assign(this.opsPrefs,JSON.parse(sessionStorage.getItem(storageKey(id))||"{}"));}catch{}
    },
    dismissOpsCommand(){ this.opsPopover=""; this.opsMatches=[]; this.opsChoice=0; this.opsDraft=""; },
    opsModelName(){return this.opsPrefs.model||this.opsCfg?.model||(this.opsCfg?.api_format==="mock"?"Mock":"未设置模型");},
    opsEffort(){
      const e=this.opsCfg?.reasoning_effort;
      return e && !["auto","none"].includes(e)?e[0].toUpperCase()+e.slice(1):"";
    },
    opsUsagePercent(){
      const c=this.opsContext;
      return c?.limit>0?Math.min(100,Math.max(0,c.used/c.limit*100)):null;
    },
    opsUsageLabel(){
      const c=this.opsContext;
      if(!c) return this.opsContextLoading?"正在读取上下文…":"上下文用量暂不可用";
      const n=this.opsUsagePercent();
      return "上下文约 "+c.used.toLocaleString()+ (n===null?" tokens · 预算未知":" / "+c.limit.toLocaleString()+" tokens · "+(n>0&&n<1?"<1":Math.round(n))+"%");
    },
    async refreshOpsContext(){
      const seq=++this.opsContextSeq, id=this.opsSessionId;
      const query=new URLSearchParams();
      if(id) query.set("session_id",id);
      if(this.opsPrefs.model) query.set("model",this.opsPrefs.model);
      this.opsContextLoading=true;
      try{
        const response=await fetch("/api/ops/context?"+query,{credentials:"same-origin",cache:"no-store"});
        const data=response.ok?await response.json():null;
        if(seq===this.opsContextSeq && id===this.opsSessionId) this.opsContext=data;
      }catch{if(seq===this.opsContextSeq) this.opsContext=null;}
      finally{if(seq===this.opsContextSeq) this.opsContextLoading=false;}
    },
    filterOpsCommands(event){
      const text=event.target.value;
      if(this.opsPopover && this.opsPopover!=="slash") this.dismissOpsCommand();
      if(event.isComposing || !/^\/[\w\u3400-\u9fff-]*$/u.test(text)){
        if(this.opsPopover==="slash") this.dismissOpsCommand();
        return;
      }
      const query=text.slice(1).toLowerCase();
      this.opsMatches=commands.filter(c=>c.key.startsWith(query)||c.label.includes(query));
      this.opsChoice=0; this.opsPopover=this.opsMatches.length?"slash":"";
      this.$nextTick(()=>{if(this.$refs.opsPalette) this.$refs.opsPalette.scrollTop=0;});
    },
    opsCommandKey(event){
      if(event.isComposing || event.keyCode===229 || !this.opsPopover) return;
      if(event.key==="Escape"){
        event.preventDefault();event.stopPropagation();
        if(this.opsPopover==="slash"){this.opsInput="";this.resetOpsInputHeight();}
        this.dismissOpsCommand();return;
      }
      if(this.opsPopover!=="slash" || event.shiftKey) return;
      if(["ArrowUp","ArrowDown"].includes(event.key)){
        event.preventDefault();
        const n=this.opsMatches.length;
        this.opsChoice=(this.opsChoice+(event.key==="ArrowUp"?-1:1)+n)%n;
        this.$nextTick(()=>this.$refs.opsPalette?.querySelector('[aria-selected="true"]')?.scrollIntoView({block:"nearest"}));
      }else if(event.key==="Tab"){
        event.preventDefault(); this.runOpsCommand(this.opsMatches[this.opsChoice].key);
      }
    },
    async showOpsPopover(which){
      const visible=this.opsPopover===which;
      this.dismissOpsCommand(); if(visible) return;
      this.opsPopover=which;
      if(which==="model") this.opsDraft=this.opsPrefs.model;
      if(which==="acp" || which==="acp-cache") await this.refreshOpsContext();
      if(which==="model" || which==="feedback") this.$nextTick(()=>(which==="model"?this.$refs.opsCommandEntry:this.$refs.opsFeedbackEntry)?.focus());
    },
    setOpsPermission(chatOnly){
      this.opsPrefs.chatOnly=chatOnly; this.rememberOpsPrefs(); this.dismissOpsCommand();
      this.$refs.opsInputBox.focus();
    },
    async applyOpsDraft(){
      const text=this.opsDraft.trim();
      if(this.opsPopover==="model"){
        this.opsPrefs.model=text; this.rememberOpsPrefs(); this.opsContext=null; this.refreshOpsContext();
      }else if(this.opsPopover==="feedback"){
        if(!text || this.opsSaving || !this.opsSessionId) return;
        const session=this.opsSessionId; this.opsSaving=true;
        try{
          const body=new FormData();
          body.append("file",new File([text],"feedback-"+Date.now()+".txt",{type:"text/plain"}));
          const r=await fetch("/api/ops/sessions/"+encodeURIComponent(session)+"/workspace",{method:"POST",body,credentials:"same-origin"});
          if(!r.ok) throw new Error((await r.json()).detail||"反馈保存失败");
          if(session!==this.opsSessionId) return;
          this.flash("反馈已保存到工作区");
          if(this.opsPanel) await this.refreshOpsFiles();
        }catch(error){this.flash(error.message);return;}
        finally{this.opsSaving=false;}
      }
      this.dismissOpsCommand(); this.$refs.opsInputBox.focus();
    },
    async runOpsCommand(key){
      if(!key) return;
      this.opsInput=""; this.resetOpsInputHeight(); this.dismissOpsCommand();
      if(key==="file"){this.$refs.opsFileInput.click(); return;}
      if(key==="plan"){
        this.opsPrefs.plan=!this.opsPrefs.plan; this.rememberOpsPrefs(); this.$refs.opsInputBox.focus();return;
      }
      if(["feedback","export"].includes(key) && !this.opsSessionId){this.flash("请先打开一个会话");return;}
      if(key==="export"){
        const a=document.createElement("a");
        a.href="/api/ops/sessions/"+encodeURIComponent(this.opsSessionId)+"/export";
        a.download=this.opsSessionId+".zip"; a.click(); return;
      }
      if(key==="compact") return this.compactOpsSession("");
      if(key==="summary"){if(this.opsPanel!=="summary") await this.toggleOpsPanel("summary");return;}
      if(key==="workspace"){await this.openOpsTab("");await this.refreshOpsFiles();return;}
      if(key==="skills") return this.showOpsDocs();
      return this.showOpsPopover(key);
    },
    opsExactCommand(text){return commands.find(c=>"/"+c.key===text.toLowerCase())?.key;},
  };
}
