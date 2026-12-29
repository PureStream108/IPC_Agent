function ipcOpsChat() {
  return {
      async openOpsAgent(){
        this.showOps=true; this.opsSidebar=window.innerWidth>760;
        try{
          this.opsCfg=await this.api("GET","/api/ops/config");
          await this.loadOpsSessions();
          if(this.opsSessionId) await this.selectOpsSession(this.opsSessionId);
          else this.refreshOpsContext();
        }catch(error){}
      },
      conversationDrafts: new Map(),
      switchChatDraft(id){
        if(this.opsSessionId===id) return;
        if(this.opsSessionId) this.conversationDrafts.set(this.opsSessionId,{
          text:this.opsInput,files:this.opsAttachments,retry:this.opsRetryMessage,
          error:this.opsError,queue:this.opsNextCalls,
        });
        const draft=this.conversationDrafts.get(id);
        this.opsInput=draft?.text||""; this.opsAttachments=draft?.files||[];
        this.opsRetryMessage=draft?.retry||null; this.opsError=draft?.error||"";
        this.opsNextCalls=draft?.queue||[];
        this.pendingQuestions=[]; this.questionError=""; this.questionRequest++;
        this.opsSessionId=id;
      },
      async loadOpsSessions(){
        const data=await this.api("GET","/api/ops/sessions");
        this.opsSessions=data.sessions||[];
        if(this.opsSessionId&&!this.opsSessions.some(session=>session.id===this.opsSessionId)) this.switchChatDraft(null);
        if(!this.opsSessionId&&this.opsSessions.length) this.switchChatDraft(this.opsSessions[0].id);
      },
      async selectOpsSession(sessionId,preserveLive=false){
        const request=++this.opsSelection;
        const data=await this.api("GET","/api/ops/sessions/"+encodeURIComponent(sessionId));
        if(request!==this.opsSelection) return;
        if(this.opsWorkspaceId!==sessionId){this.resetOpsPanel(sessionId);this.resetOpsCommands(sessionId);}
        if(!preserveLive && window.innerWidth<=760) this.opsSidebar=false;
        this.opsActivity=data.events||[];
        this.opsProjectIds=data.project_ids||[];
        const changed=this.opsSessionId!==sessionId;
        this.switchChatDraft(sessionId);
        this.opsMessages=data.messages||[];
        const active=data.active_run||null;
        if(!active || !preserveLive) this.refreshOpsContext();
        if(active){
          this.opsRunId=active.id; this.opsBusy=true;
          this.opsInterrupting=!!active.cancel_requested;
          if(!this.opsStreaming && data.active_stream){
            this.opsAnswer=data.active_stream.text||"";
            this.opsReasoning=data.active_stream.reasoning||"";
            if(this.opsReasoning) this.opsReasoningOpen=true;
          }
        }else if(!this.opsStreaming){
          this.opsRunId=null; this.opsBusy=false; this.opsInterrupting=false;
          this.opsAnswer=""; this.opsReasoning=""; this.opsToolNames=[];
        }
        await this.loadQuestions();
        if(request!==this.opsSelection) return;
        if(this.opsPanel && !preserveLive) await this.refreshOpsFiles();
        if(this.opsPanel==="summary") await this.loadOpsSummary();
        this.scrollOpsToLatest(false);
        if(changed && request===this.opsSelection && this.opsNextCalls.length && !this.opsRetryMessage){
          await this.drainOpsNextCalls();
        }
      },
      async pollOpsRun(){
        if(!this.showOps || !this.opsSessionId || !this.opsRunId || this.opsStreaming) return;
        const sessionId=this.opsSessionId, runId=this.opsRunId;
        try{
          await this.selectOpsSession(sessionId,true);
          if(this.opsSessionId!==sessionId) return;
          if(!this.opsRunId || this.opsRunId!==runId){
            await this.loadOpsSessions();
            await this.drainOpsNextCalls();
          }
        }catch(error){}
      },
      opsIsAtBottom(){
        const element=this.$refs.opsMessages;
        return !element || element.scrollHeight-element.scrollTop-element.clientHeight<32;
      },
      updateOpsScrollState(){ this.opsAtBottom=this.opsIsAtBottom(); },
      scrollOpsToLatest(smooth=false){
        this.$nextTick(()=>{
          const element=this.$refs.opsMessages; if(!element) return;
          element.scrollTo({top:element.scrollHeight,behavior:smooth?'smooth':'auto'});
          this.opsAtBottom=true;
        });
      },
      noteOpsToolEvent(event){
        if(!event || event.kind!=="tool") return;
        const label=event.label||"";
        if(!label.includes("·")) return;
        const name=label.split("·").pop().trim();
        if(name) this.opsToolNames.push(name);
      },
      onOpsInputEnter(event){
        if(event.shiftKey || event.isComposing || event.keyCode===229) return;
        event.preventDefault();
        if(!this.opsInput.trim()) return;
        this.sendOpsMessage();
      },
      onQuestionEnter(event, questionId){
        if(event.isComposing || event.keyCode===229 || event.shiftKey) return;
        event.preventDefault();
        this.answerQuestion(questionId);
      },
      autoGrowOpsInput(){
        const element=this.$refs.opsInputBox; if(!element) return;
        element.style.height="auto";
        element.style.height=Math.min(element.scrollHeight,200)+"px";
      },
      resetOpsInputHeight(){
        this.$nextTick(()=>{
          const element=this.$refs.opsInputBox;
          if(element) element.style.height="auto";
        });
      },
      newOpsSession(){ ++this.opsSelection; this.switchChatDraft(null); this.resetOpsPanel(null); this.resetOpsCommands(null); this.refreshOpsContext(); if(window.innerWidth<=760) this.opsSidebar=false; this.opsSessionId=null; this.opsMessages=[]; this.opsInput=""; this.opsAttachments=[]; this.opsRunId=null; this.opsNextCalls=[]; this.opsStreaming=false; this.opsInterrupting=false; this.opsAtBottom=true; this.opsAnswer=""; this.opsReasoning=""; this.opsToolNames=[]; this.opsError=""; this.opsRetryMessage=null; this.pendingQuestions=[]; this.resetOpsInputHeight(); },
      removeOpsAttachment(id){ this.opsAttachments=this.opsAttachments.filter(item=>item.id!==id); },
      async uploadOpsFiles(event){
        const files=Array.from(event.target.files||[]); event.target.value="";
        if(!files.length || this.opsUploading) return;
        const draftFiles=this.opsAttachments;
        if(this.opsAttachments.length+files.length>10){ this.flash("You can attach up to 10 files per message"); return; }
        this.opsUploading=true;
        try{
          for(const file of files){
            const form=new FormData(); form.append("file",file);
            const response=await fetch("/api/ops/uploads",{method:"POST",body:form,credentials:"same-origin"});
            const text=await response.text(); let data=null; try{ data=text?JSON.parse(text):null; }catch(error){}
            if(!response.ok) throw new Error((data&&data.detail)||("upload failed: "+response.status));
            draftFiles.push(data);
          }
        }catch(error){ this.flash(error.message||"upload failed"); }
        finally{ this.opsUploading=false; }
      },
      async deleteOpsSession(sessionId){
        if(!confirm("Delete this conversation?")) return;
        await this.api("DELETE","/api/ops/sessions/"+encodeURIComponent(sessionId));
        this.forgetOpsTabs(sessionId);
        if(this.opsSessionId===sessionId) this.newOpsSession();
        this.conversationDrafts.delete(sessionId);
        await this.loadOpsSessions();
        if(this.opsSessionId) await this.selectOpsSession(this.opsSessionId);
      },
      async interruptOpsRun(){
        if(!this.opsBusy) return true;
        this.opsInterrupting=true;
        if(!this.opsRunId || !this.opsSessionId){ this.opsInterrupting=false; return false; }
        try{
          const result=await this.api("POST","/api/ops/chat/interrupt",{session_id:this.opsSessionId,run_id:this.opsRunId});
          if(!result.ok && result.status!=="interrupting") this.flash("IPC run is no longer active");
          return !!result.ok;
        }catch(error){
          this.opsInterrupting=false;
          this.flash(error.message||"could not interrupt IPC");
          return false;
        }
      },
      async sendOpsMessage(){
        if(this.opsUploading) return;
        const message=this.opsInput.trim(); if(!message) return;
        const command=this.opsPopover==="slash"?this.opsMatches[this.opsChoice]?.key:this.opsExactCommand(message);
        if(command) return this.runOpsCommand(command);
        if(!this.opsCfg?.configured) return;
        const compactCommand=/^\/compact(?:\s+([\s\S]*))?$/i.exec(message);
        if(compactCommand){
          this.opsInput=""; this.resetOpsInputHeight();
          await this.compactOpsSession((compactCommand[1]||"").trim());
          return;
        }
        const attachments=[...this.opsAttachments];
        this.opsInput=""; this.resetOpsInputHeight(); this.opsAttachments=[];
        if(this.opsBusy){
          this.opsNextCalls.push({id:"next-"+Date.now()+"-"+this.opsNextCalls.length,message,attachments,options:this.opsOptions()});
          return;
        }
        await this.runOpsMessage(message,attachments);
      },
      async compactOpsSession(instructions){
        if(!this.opsSessionId){ this.flash("Start a conversation before compacting it."); return; }
        if(this.opsBusy){ this.flash("IPC is still working — stop the run before compacting."); return; }
        if(this.opsCompacting) return;
        this.opsCompacting=true;
        const id=this.opsSessionId;
        try{
          const result=await this.api("POST","/api/ops/sessions/"+encodeURIComponent(this.opsSessionId)+"/compact",{instructions:instructions||"",options:this.opsOptions()});
          if(this.opsSessionId!==id) return;
          this.refreshOpsContext();
          this.opsMessages.push({
            id:"compact-"+Date.now(), role:"note", created_at:new Date().toISOString(),
            content:this.compactionNote(result)
          });
          this.scrollOpsToLatest(true);
        }catch(error){
          this.flash(error.message||"could not compact this conversation");
        }finally{ this.opsCompacting=false; }
      },
      compactionNote(result){
        if(!result || !result.compacted) return "Context left as is — not enough history to compact yet.";
        const parts=["Context compacted: "+result.messages_before+" → "+result.messages_after+" messages"];
        if(result.tokens_before) parts.push("~"+result.tokens_before+" → ~"+(result.tokens_after||"?")+" tokens");
        const summary=result.summary||{};
        const facts=(summary.verified_facts||[]).length;
        const dead=(summary.failed_paths||[]).length;
        if(facts) parts.push(facts+" verified fact"+(facts===1?"":"s")+" kept");
        if(dead) parts.push(dead+" ruled-out path"+(dead===1?"":"s")+" kept");
        if(result.degraded) parts.push("summary degraded to the deterministic projection");
        return parts.join(" · ");
      },
      removeOpsNextCall(id){ this.opsNextCalls=this.opsNextCalls.filter(item=>item.id!==id); },
      async drainOpsNextCalls(){
        if(this.opsBusy || this.opsStreaming || !this.opsNextCalls.length) return;
        const next=this.opsNextCalls.shift();
        await this.runOpsMessage(next.message,next.attachments||[],next.display,next.options);
      },
      retryOpsMessage(){
        const pending=this.opsRetryMessage;
        if(!pending || pending.sessionId!==this.opsSessionId || this.opsBusy || this.opsUploading) return;
        this.opsError=""; this.opsRetryMessage=null;
        this.runOpsMessage(pending.message,pending.attachments||[],pending.display,pending.options);
      },
      opsStatusLine(){
        if(!this.opsBusy) return this.opsToolNames.length?("Used "+this.opsToolNames.length+" tool"+(this.opsToolNames.length===1?"":"s")):"Done";
        const seconds=this.opsRunStartedAt?Math.max(0,Math.round((this.nowMs-this.opsRunStartedAt)/1000)):0;
        const label=this.opsToolNames.length?("Running tools ("+this.opsToolNames.length+")"):"Working";
        return label+" · "+seconds+"s";
      },
      async runOpsMessage(message,attachments,displayOverride,options=this.opsOptions()){
        this.opsBusy=true;
        this.opsStreaming=true;
        this.opsInterrupting=false; this.opsRunId=null;
        this.opsError=""; this.opsRetryMessage=null;
        this.opsAnswer=""; this.opsReasoning=""; this.opsToolNames=[]; this.opsReasoningOpen=true;
        this.opsRunStartedAt=Date.now();
        const displayMessage=displayOverride||(attachments.length?message+"\n\n[Attached: "+attachments.map(item=>item.filename).join(", ")+"]":message);
        const temporary={id:"temp-"+Date.now(),role:"user",content:displayMessage,created_at:new Date().toISOString()};
        this.opsMessages.push(temporary);
        this.scrollOpsToLatest(true);
        let completed=null, acknowledged=false;
        try{
          const chatPayload={message,session_id:this.opsSessionId,attachments:attachments.map(item=>item.id),options};
          const streamSupported=typeof ReadableStream!=="undefined";
          const response=await fetch(streamSupported ? "/api/ops/chat/stream" : "/api/ops/chat",{
            method:"POST",
            headers:{"Content-Type":"application/json","Accept":"application/x-ndjson"},
            credentials:"same-origin",
            body:JSON.stringify(chatPayload)
          });
          if(!response.ok){
            const text=await response.text(); let data=null;
            try{ data=text?JSON.parse(text):null; }catch(error){}
            throw new Error((data&&data.detail)||("error "+response.status));
          }
          let buffer="";
          const processEvent=(event)=>{
            if(!event||typeof event!=="object") return;
            if(event.type==="session"){
              acknowledged=true;
              this.opsSessionId=event.session_id;
              this.rememberOpsPrefs();
              if(this.opsWorkspaceId!==event.session_id) this.resetOpsPanel(event.session_id);
            }
            else if(event.type==="run"){
              this.opsRunId=event.run_id;
              if(this.opsInterrupting) this.interruptOpsRun();
            }
            else if(event.type==="delta"){ this.opsAnswer+=event.text||""; this.opsReasoningOpen=false; if(this.opsAtBottom) this.scrollOpsToLatest(false); }
            else if(event.type==="thinking"){ this.opsReasoning+=event.text||""; if(this.opsAtBottom) this.scrollOpsToLatest(false); }
            else if(event.type==="log"){
              this.noteOpsToolEvent(event.event);
              if(event.event?.label) this.opsActivity.push(event.event);
              this.loadQuestions().catch(()=>{});
            }
            else if(event.type==="complete") completed=event.response;
            else if(event.type==="error") throw new Error(event.error||"IPC stream failed");
          };
          if(!streamSupported) completed=await response.json();
          else if(!response.body) throw new Error("Missing stream response");
          else{
            const reader=response.body.getReader(), decoder=new TextDecoder();
            while(true){
              const chunk=await reader.read();
              if(chunk.done) break;
              buffer+=decoder.decode(chunk.value,{stream:true});
              const lines=buffer.split(/\r?\n/); buffer=lines.pop()||"";
              for(const line of lines){ if(line.trim()) processEvent(JSON.parse(line)); }
            }
            buffer+=decoder.decode();
            if(buffer.trim()) processEvent(JSON.parse(buffer));
          }
          if(!completed) throw new Error("IPC stream ended without a final response");
          const responseData=completed;
          this.opsSessionId=responseData.session_id||this.opsSessionId;
          this.rememberOpsPrefs();
          this.opsAnswer=""; this.opsReasoning="";
          const refreshed=await Promise.allSettled([this.loadOpsSessions(),this.selectOpsSession(this.opsSessionId,true)]);
          if(refreshed.some(r=>r.status==="rejected")) this.opsError="消息已发送，刷新失败";
          if(responseData.proposal_error) this.flash(responseData.proposal_error);
        }catch(error){
          if(!acknowledged && !completed) this.opsMessages=this.opsMessages.filter(item=>item.id!==temporary.id);
          this.opsAnswer=""; this.opsReasoning="";
          this.opsError=error.message||"IPC stream failed";
          if(!completed && !acknowledged) this.opsRetryMessage={message,attachments,options,sessionId:this.opsSessionId};
          else if(this.opsSessionId) await this.selectOpsSession(this.opsSessionId,true).catch(()=>{});
        }finally{
          this.opsBusy=false; this.opsStreaming=false; this.opsInterrupting=false; this.opsRunId=null;
          this.opsToolNames=[];
          await this.drainOpsNextCalls();
        }
      },
  };
}
