function ipcCtfGraph() {
  return {
      buildElements(){
        const d=this.current; if(!d) return {nodes:[],edges:[]};
        const nodes=[], edges=[]; const have=new Set();
        const add=(id,data)=>{
          if(have.has(id))return;
          have.add(id);
          const size=this.nodeSize(data.label,data.ntype);
          nodes.push({data:{id,...data,width:size.width,height:size.height}});
        };
        for(const item of this.foundationItems()){
          const key=String(item?.key||""); if(!key) continue;
          const result=this.resultKey(item.result);
          add(this.itemNodeId(key),{label:this.itemGraphLabel(item),ntype:"item",kind:"item",itemKey:key,itemKind:String(item.kind||"item"),result,required:item.required!==false,description:String(item.description||"")});
        }
        for(const unit of this.foundationWork()){
          if(unit?.id===null||unit?.id===undefined) continue;
          const status=this.workStatus(unit.status);
          const itemKey=String(unit.item||"");
          add(this.workNodeId(unit.id),{label:this.workGraphLabel(unit,status),ntype:"work_"+status,kind:"work",workId:unit.id,itemKey,workStatus:status,member:unit.member||null,question:String(unit.question||"")});
          if(itemKey&&have.has(this.itemNodeId(itemKey))){
            edges.push({data:{id:this.workEdgeId(unit.id,itemKey),source:this.workNodeId(unit.id),target:this.itemNodeId(itemKey),etype:"work",label:""}});
          }
        }
        for(const seat of this.projectMembers()){
          const name=String(seat?.member||""); if(!name) continue;
          add(this.memberNodeId(name),{label:name.toUpperCase(),ntype:"member",kind:"member",member:name,workId:seat.work_id??null,itemKey:String(seat.item_key||"")});
          if(seat.work_id!==null&&seat.work_id!==undefined&&have.has(this.workNodeId(seat.work_id))){
            edges.push({data:{id:this.memberEdgeId(name,seat.work_id),source:this.memberNodeId(name),target:this.workNodeId(seat.work_id),etype:"context",label:""}});
          }
        }
        return {nodes,edges:this.decorateCtfEdges(edges)};
      },
      truncate(text,n){ text=(text||"").trim(); return text.length>n ? text.slice(0,n-1)+"..." : text; },
      foundationPayload(){ const foundation=this.current?.foundation; return foundation&&typeof foundation==="object"&&!Array.isArray(foundation) ? foundation : {}; },
      foundationItems(){ const items=this.foundationPayload().items; return Array.isArray(items) ? items : []; },
      foundationWork(){ const work=this.foundationPayload().work; return Array.isArray(work) ? work : []; },
      itemNodeId(key){ return "item:"+key; },
      workNodeId(id){ return "work:"+id; },
      memberNodeId(name){ return "member:"+name; },
      workEdgeId(id,itemKey){ return `E${id}_${String(itemKey).replace(/[^A-Za-z0-9_-]/g,"_")}`; },
      memberEdgeId(name,workId){ return `C${String(name).replace(/[^A-Za-z0-9_-]/g,"_")}_${workId}`; },
      resultKey(result){ return CTF_RESULT_LABELS[result] ? result : ""; },
      resultLabel(result){ return CTF_RESULT_LABELS[this.resultKey(result)] || "待判定"; },
      resultClass(result){ return CTF_RESULT_CLASSES[this.resultKey(result)] || "bg-slate-100 text-slate-500"; },
      workStatus(status){ return CTF_WORK_LABELS[status] ? status : "open"; },
      workStatusLabel(status){ return CTF_WORK_LABELS[this.workStatus(status)]; },
      itemGraphLabel(item){ return `${this.truncate(item?.description||item?.key||"item",40)}\n${this.resultLabel(item?.result)}`; },
      workGraphLabel(unit,status){ return `w${unit.id} · ${this.truncate(unit?.item||unit?.kind||"work",18)}\n${this.workStatusLabel(status)}${unit.member?" · "+unit.member:""}`; },
      itemWorkCount(key){ return this.foundationWork().filter(unit=>String(unit?.item||"")===String(key)).length; },
      decorateCtfEdges(edges){
        const groups=new Map();
        for(const edge of edges){
          const data=edge.data;
          const key=[data.source,data.target].sort().join("\u0000");
          if(!groups.has(key)) groups.set(key,[]);
          groups.get(key).push(data);
        }
        const colors={work:"#8b5cf6",context:"#7ca6c5"};
        for(const group of groups.values()){
          group.forEach((data,index)=>{
            const offset=group.length===1 ? 32 : (index-(group.length-1)/2)*48;
            data.curveStyle=data.etype==="context" ? "taxi" : "unbundled-bezier";
            data.curveDistances=[data.source>data.target ? -offset : offset];
            data.curveWeights=[0.5];
            data.lineColor=colors[data.etype]||"#94a3b8";
          });
        }
        return edges;
      },
      graphStyles(){
        const fontFamily='"PingFang SC","Microsoft YaHei","Noto Sans SC",-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif';
        const common={"text-valign":"center","text-halign":"center","font-family":fontFamily};
        return [
          {selector:"node",style:{...common,"label":"data(label)","color":"#1e293b","font-size":"11px","font-weight":600,"line-height":1.38,"text-wrap":"wrap","text-max-width":"156px","text-overflow-wrap":"anywhere","width":"data(width)","height":"data(height)","shape":"round-rectangle","background-color":"#fff","border-width":1.5,"border-color":"#818cf8","overlay-opacity":0}},
          {selector:'node[ntype="item"]',style:{"background-color":"#f8fafc","border-color":"#94a3b8","text-max-width":"150px"}},
          {selector:'node[ntype="item"][result="supported"]',style:{"background-color":"#ecfdf5","border-color":"#059669","color":"#065f46"}},
          {selector:'node[ntype="item"][result="contradicted"]',style:{"background-color":"#fff1f2","border-color":"#e11d48","color":"#9f1239"}},
          {selector:'node[ntype="item"][result="insufficient"]',style:{"background-color":"#fffbeb","border-color":"#d97706","color":"#92400e"}},
          {selector:'node[ntype="item"][result="not_applicable"]',style:{"background-color":"#f1f5f9","border-color":"#94a3b8","border-style":"dashed","color":"#64748b"}},
          {selector:'node[ntype="work_open"]',style:{"background-color":"#f1f5f9","border-color":"#94a3b8","border-style":"dashed","color":"#64748b","font-size":"10px","text-max-width":"140px"}},
          {selector:'node[ntype="work_claimed"]',style:{"background-color":"#fffbeb","border-color":"#d97706","color":"#92400e","font-size":"10px","text-max-width":"140px"}},
          {selector:'node[ntype="work_done"]',style:{"background-color":"#f5f3ff","border-color":"#8b5cf6","color":"#5b21b6","font-size":"10px","text-max-width":"140px"}},
          {selector:'node[ntype="work_dropped"]',style:{"background-color":"#fff1f2","border-color":"#fb7185","border-style":"dashed","color":"#9f1239","font-size":"10px","text-max-width":"140px"}},
          {selector:'node[ntype="member"]',style:{"background-color":"#f0f9ff","border-color":"#0284c7","color":"#075985","shape":"hexagon","text-max-width":"100px"}},
          {selector:"node.manual",style:{"underlay-color":"#6366f1","underlay-opacity":0.12,"underlay-padding":5}},
          {selector:"node.is-dragging",style:{"border-color":"#4338ca","border-width":2.5,"underlay-opacity":0.2,"z-index":1000,"opacity":1}},
          {selector:"edge",style:{"width":1.8,"curve-style":"data(curveStyle)","control-point-step-size":44,"control-point-distances":"data(curveDistances)","control-point-weights":"data(curveWeights)","taxi-direction":"vertical","taxi-turn":36,"taxi-turn-min-distance":16,"line-color":"data(lineColor)","target-arrow-color":"data(lineColor)","target-arrow-shape":"triangle","target-arrow-fill":"filled","arrow-scale":0.8,"line-cap":"round","opacity":0.82,"label":"data(label)","font-size":"9px","color":"#64748b","min-zoomed-font-size":10,"text-rotation":"autorotate","text-margin-y":-8,"text-max-width":"180px","text-wrap":"ellipsis","text-background-color":"#f8fafc","text-background-opacity":0.95,"text-background-padding":3,"text-border-width":1,"text-border-color":"#e2e8f0","text-border-opacity":0.65}},
          {selector:'edge[etype="work"]',style:{"color":"#6d28d9","text-background-color":"#f5f3ff"}},
          {selector:'edge[etype="context"]',style:{"line-style":"dashed","line-dash-pattern":[3,5],"width":1.6}},
          {selector:"node.focus",style:{"border-width":2.8,"border-color":"#4338ca","z-index":1000,"underlay-color":"#6366f1","underlay-opacity":0.14,"underlay-padding":6,"overlay-color":"#c7d2fe","overlay-opacity":0.12,"overlay-padding":7}},
          {selector:"edge.focus",style:{"width":2.8,"opacity":1,"z-index":1000,"overlay-color":"#93c5fd","overlay-opacity":0.18,"overlay-padding":5}},
          {selector:".highlight",style:{"z-index":999}},
          {selector:"node.faded",style:{"opacity":0.24}},
          {selector:"edge.faded",style:{"opacity":0.09}},
          {selector:".fresh",style:{"opacity":0}},
        ]; },
      layoutOpts(fit=true, animate=true){ return {name:"dagre",rankDir:"TB",ranker:"longest-path",nodeSep:88,rankSep:116,edgeSep:36,padding:64,fit,animate,animationDuration:520,animationEasing:"ease-in-out-cubic"}; },
      nodeSize(label,ntype){
        const presets={
          item:{fontSize:11,maxTextWidth:150,minWidth:108,minHeight:56,paddingX:16,paddingY:12},
          work_open:{fontSize:10,maxTextWidth:140,minWidth:100,minHeight:58,paddingX:16,paddingY:13},
          work_claimed:{fontSize:10,maxTextWidth:140,minWidth:100,minHeight:58,paddingX:16,paddingY:13},
          work_done:{fontSize:10,maxTextWidth:140,minWidth:100,minHeight:58,paddingX:16,paddingY:13},
          work_dropped:{fontSize:10,maxTextWidth:140,minWidth:100,minHeight:58,paddingX:16,paddingY:13},
          member:{fontSize:11,maxTextWidth:100,minWidth:112,minHeight:64,paddingX:18,paddingY:14},
        };
        const preset=presets[ntype]||{fontSize:11,maxTextWidth:156,minWidth:92,minHeight:54,paddingX:18,paddingY:12};
        const measured=this.measureWrappedText(label,preset.maxTextWidth,preset.fontSize);
        return {
          width:Math.max(preset.minWidth,Math.ceil(measured.width+preset.paddingX*2)),
          height:Math.max(preset.minHeight,Math.ceil(measured.height+preset.paddingY*2)),
        };
      },
      measureWrappedText(text,maxWidth,fontSize){
        const content=(text||"").trim()||" ";
        const lines=[]; let currentWidth=0,currentChars=0,maxLineWidth=0;
        const pushLine=()=>{ if(currentChars===0&&lines.length>0)lines.push(0); else if(currentChars>0)lines.push(currentWidth); maxLineWidth=Math.max(maxLineWidth,currentWidth); currentWidth=0; currentChars=0; };
        for(const char of Array.from(content)){
          if(char==="\n"){ pushLine(); continue; }
          const charWidth=this.estimateLabelCharWidth(char,fontSize);
          if(currentChars>0&&currentWidth+charWidth>maxWidth) pushLine();
          currentWidth+=charWidth; currentChars+=1;
        }
        pushLine();
        const lineCount=Math.max(1,lines.length);
        return {width:Math.min(maxWidth,Math.max(fontSize*1.6,maxLineWidth)),height:lineCount*fontSize*1.35};
      },
      estimateLabelCharWidth(char,fontSize){
        if(/\s/.test(char)) return fontSize*0.35;
        if(/[\u1100-\u115F\u2E80-\uA4CF\uAC00-\uD7A3\uF900-\uFAFF\uFE10-\uFE6F\uFF00-\uFF60\uFFE0-\uFFE6]/.test(char)) return fontSize;
        return fontSize*0.58;
      },
      snapshotNodePositions(){
        const positions=new Map();
        if(!this.cy) return positions;
        this.cy.nodes().forEach(n=>positions.set(n.id(),{x:n.position("x"),y:n.position("y")}));
        return positions;
      },
      anchorPositionFromIds(nodeIds,previousPositions,offset=36){
        const anchors=[];
        for(const nodeId of nodeIds){
          if(!nodeId) continue;
          const direct=this.cy?.getElementById(nodeId);
          if(direct?.length){ anchors.push({x:direct.position("x"),y:direct.position("y")}); continue; }
          const previous=previousPositions.get(nodeId);
          if(previous) anchors.push(previous);
        }
        if(!anchors.length) return null;
        const center=anchors.reduce((acc,pos)=>({x:acc.x+pos.x,y:acc.y+pos.y}),{x:0,y:0});
        return {x:center.x/anchors.length,y:center.y/anchors.length+offset};
      },
      initialPositionForNode(nodeData,previousPositions){
        if(!this.current) return null;
        const previous=previousPositions.get(nodeData.id);
        if(previous) return previous;
        if(nodeData.kind==="work"){
          return nodeData.itemKey ? this.anchorPositionFromIds([this.itemNodeId(nodeData.itemKey)],previousPositions,32) : null;
        }
        if(nodeData.kind==="member"){
          const workId=nodeData.workId;
          if(workId===null||workId===undefined) return null;
          return this.anchorPositionFromIds([this.workNodeId(workId)],previousPositions,44);
        }
        return null;
      },
      fadeInFreshElement(element){
        if(!element||element.length===0) return;
        element.addClass("fresh");
        setTimeout(()=>{
          if(!element.inside()) return;
          element.animate({style:{opacity:1}},{duration:500,complete:()=>{ if(element.inside()) element.removeStyle("opacity"); }});
          element.removeClass("fresh");
        },30);
      },
      syncCtfLayoutMemory(){
        this._ctfManualByProject ||= new Map();
        if(this._ctfLayoutProject!==this.selectedId){
          this._ctfLayoutProject=this.selectedId;
          this._ctfManualPositions=this._ctfManualByProject.get(this.selectedId)||new Map();
          this._ctfManualByProject.set(this.selectedId,this._ctfManualPositions);
        }
        return this._ctfManualPositions;
      },
      rememberCtfNodePosition(node){
        const positions=this.syncCtfLayoutMemory();
        positions.set(node.id(),{...node.position()});
        node.addClass("manual");
      },
      restoreCtfManualPositions(){
        if(!this.cy || this.workspaceMode!=="ctf") return;
        const positions=this.syncCtfLayoutMemory();
        for(const [id,position] of positions){
          const node=this.cy.getElementById(id);
          if(node.length) { node.position(position); node.addClass("manual"); }
        }
      },
      ctfManualPositionCount(){ return this.syncCtfLayoutMemory().size; },
      nextCtfOpenPosition(){
        const positions=[...this.snapshotNodePositions().values()];
        const right=Math.max(...positions.map(point=>point.x),0)+230;
        const top=Math.min(...positions.map(point=>point.y),0);
        return {x:right,y:top+(positions.size%5)*112};
      },
      bindCtfGraphInteractions(){
        this.cy.on("tap","node",event=>this.onNodeTap(event));
        this.cy.on("tap","edge",event=>this.onEdgeTap(event));
        this.cy.on("tap",event=>{ if(event.target===this.cy) this.clearSelection(); });
        this.cy.on("mouseover","node",()=>{ document.getElementById("cy").style.cursor="grab"; });
        this.cy.on("mouseout","node",()=>{ document.getElementById("cy").style.cursor=""; });
        this.cy.on("grabon","node",event=>{
          document.getElementById("cy").style.cursor="grabbing";
          event.target.addClass("is-dragging");
          this.rememberCtfNodePosition(event.target);
        });
        this.cy.on("freeon","node",event=>{
          document.getElementById("cy").style.cursor="grab";
          event.target.removeClass("is-dragging");
          this.rememberCtfNodePosition(event.target);
        });
        this.cy.on("layoutstop",()=>this.restoreCtfManualPositions());
        if(!this._flowVisibilityBound){
          this._flowVisibilityBound=true;
          document.addEventListener("visibilitychange",()=>{
            if(document.hidden) this.stopEdgeFlow(); else this.startEdgeFlow();
          });
        }
      },
      relayoutCtf(fit=true,animate=true){
        if(!this.cy || this.workspaceMode!=="ctf") return;
        if(this.ctfManualPositionCount()) {
          this.restoreCtfManualPositions();
          if(fit) this.cy.fit(undefined,64);
          return;
        }
        this.cy.layout(this.layoutOpts(fit,animate)).run();
      },
      resetCtfLayout(){
        if(!this.cy || this.workspaceMode!=="ctf") return;
        this.syncCtfLayoutMemory().clear();
        this.cy.nodes().removeClass("manual is-dragging");
        this.relayoutCtf(true,true);
      },
      renderGraph(fit=true){
        if(this.workspaceMode === "pentest") { this.renderPentest(fit); return; }
        const el=document.getElementById("cy"); if(!el) return;
        this.syncCtfLayoutMemory();
        const {nodes,edges}=this.buildElements();
        const viewport=this.cy ? {pan:{...this.cy.pan()},zoom:this.cy.zoom()} : null;
        if(!this.cy){
          this.cy=cytoscape({container:el,elements:[...nodes,...edges],style:this.graphStyles(),layout:this.layoutOpts(fit,false),minZoom:0.18,maxZoom:3.5,autoungrabify:false});
          this.bindCtfGraphInteractions();
          this.startEdgeFlow();
        } else {
          const wantNodes=new Set(nodes.map(n=>n.data.id));
          const wantEdges=new Set(edges.map(e=>e.data.id));
          const previousPositions=this.snapshotNodePositions();
          let changed=false;
          this.cy.nodes().forEach(node=>{
            if(!wantNodes.has(node.id())) { this._ctfManualPositions.delete(node.id()); node.remove(); changed=true; }
          });
          this.cy.edges().forEach(edge=>{ if(!wantEdges.has(edge.id())){ edge.remove(); changed=true; } });
          for(const data of nodes){
            const existing=this.cy.getElementById(data.data.id);
            if(!existing.length){
              const saved=this._ctfManualPositions.get(data.data.id);
              const position=saved||this.initialPositionForNode(data.data,previousPositions)||(this.ctfManualPositionCount() ? this.nextCtfOpenPosition() : null);
              const added=this.cy.add(position ? {...data,position} : data);
              if(saved) added.addClass("manual");
              this.fadeInFreshElement(added);
              changed=true;
            } else {
              const keys=["ntype","label","itemKey","workId","workStatus","member","result","width","height"];
              if(keys.some(key=>existing.data(key)!==data.data[key])){ existing.data(data.data); changed=true; }
            }
          }
          for(const data of edges){
            const existing=this.cy.getElementById(data.data.id);
            if(!existing.length){
              const added=this.cy.add(data);
              this.fadeInFreshElement(added);
              changed=true;
            } else if(["etype","label","curveStyle","lineColor"].some(key=>existing.data(key)!==data.data[key])){
              existing.data(data.data); changed=true;
            }
          }
          if(changed) this.relayoutCtf(fit,true);
        }
        if(!fit && viewport){ this.cy.pan(viewport.pan); this.cy.zoom(viewport.zoom); }
        this.refreshGraphDecorations();
      },
      fit(){
        if(!this.cy) return;
        if(this.workspaceMode!=='pentest'){ this.cy.fit(undefined,50); return; }
        const apply=()=>{
          if(!this.cy || this.workspaceMode!=='pentest') return;
          const nodes=this.cy.nodes();
          if(nodes.length) this.cy.fit(nodes.boundingBox({includeLabels:true,includeEdges:false}),80);
        };
        apply();
        if(this._pentestFitTimer) clearTimeout(this._pentestFitTimer);
        this._pentestFitTimer=setTimeout(()=>{
          this._pentestFitTimer=null;
          if(this.cy){ this.cy.resize(); apply(); }
        },240);
      },
      clearSelection(){ this.selectedNode=null; this.ctfInspectorOpen=false; if(this.cy)this.cy.elements().removeClass('highlight focus faded'); },
      onNodeTap(e){
        const n=e.target, kind=n.data('kind');
        if(kind==="item") this.selectItem(n.data('itemKey'));
        else if(kind==="work") this.selectWork(n.data('workId'));
        else if(kind==="member") this.selectMember(n.data('member'));
        this.sideTab="detail"; this.ctfInspectorOpen=true;
      },
      onEdgeTap(e){
        const edge=e.target;
        this.selectedNode=null;
        this.applyFocus([edge.data("source"),edge.data("target")],[edge.id()]);
        this.sideTab="detail"; this.ctfInspectorOpen=true;
      },
      selectItem(key){ this.selectedNode={type:"item",key}; this.applyGraphFocus(); },
      selectWork(id){ this.selectedNode={type:"work",id}; this.applyGraphFocus(); },
      selectMember(name){ this.selectedNode={type:"member",name}; this.applyGraphFocus(); },
      selectedNodeElement(){
        const node=this.selectedNode;
        if(!node||!this.cy) return null;
        const id=node.type==="item" ? this.itemNodeId(node.key) : node.type==="work" ? this.workNodeId(node.id) : node.type==="member" ? this.memberNodeId(node.name) : null;
        if(!id) return null;
        const element=this.cy.getElementById(id);
        return element&&element.length ? element : null;
      },
      selectedItemRecord(){ return this.selectedNode?.type==="item" ? this.foundationItems().find(item=>String(item?.key)===String(this.selectedNode.key))||null : null; },
      selectedWorkRecord(){ return this.selectedNode?.type==="work" ? this.foundationWork().find(unit=>String(unit?.id)===String(this.selectedNode.id))||null : null; },
      selectedMemberRecord(){ return this.selectedNode?.type==="member" ? this.projectMembers().find(seat=>String(seat?.member)===String(this.selectedNode.name))||null : null; },
      applyGraphFocus(){
        if(!this.cy||!this.selectedNode) return;
        const node=this.selectedNodeElement(); if(!node) return;
        const ids=new Set([node.id()]);
        const kind=node.data("kind");
        if(kind==="item"){
          this.cy.nodes('[kind="work"]').forEach(unit=>{
            if(unit.data("itemKey")!==node.data("itemKey")) return;
            ids.add(unit.id());
            const member=unit.data("member");
            if(member) ids.add(this.memberNodeId(member));
          });
        } else if(kind==="work"){
          if(node.data("itemKey")) ids.add(this.itemNodeId(node.data("itemKey")));
          if(node.data("member")) ids.add(this.memberNodeId(node.data("member")));
        } else if(kind==="member"){
          const workId=node.data("workId");
          if(workId!==null&&workId!==undefined){
            ids.add(this.workNodeId(workId));
            const unit=this.cy.getElementById(this.workNodeId(workId));
            if(unit&&unit.length&&unit.data("itemKey")) ids.add(this.itemNodeId(unit.data("itemKey")));
          }
        }
        const edges=this.cy.edges().filter(edge=>ids.has(edge.data("source"))&&ids.has(edge.data("target")));
        this.applyFocus([...ids],[...edges.map(edge=>edge.id())]);
      },
      refreshGraphDecorations(){ if(!this.selectedNode||!this.cy)return; this.applyGraphFocus(); },
      startEdgeFlow(){
        if(!this.cy || this.workspaceMode!=="ctf" || this._flowFrame || !this.edgeFlowEnabled || this.ctfReducedMotion) return;
        if(typeof document!=="undefined" && document.hidden) return;
        const tick=now=>{
          this._flowFrame=null;
          if(!this.cy || this.workspaceMode!=="ctf" || !this.edgeFlowEnabled || this.ctfReducedMotion || document.hidden) return;
          if(!this._lastFlowAt || now-this._lastFlowAt>=40){
            this.cy.edges('[etype = "work"], [etype = "context"]').style("line-dash-offset",-(now/48)%64);
            this._lastFlowAt=now;
          }
          this._flowFrame=window.requestAnimationFrame(tick);
        };
        this._flowFrame=window.requestAnimationFrame(tick);
      },
      stopEdgeFlow(){
        if(this._flowFrame) window.cancelAnimationFrame(this._flowFrame);
        this._flowFrame=null;
      },
      toggleEdgeFlow(){
        if(this.ctfReducedMotion){ this.edgeFlowEnabled=false; return; }
        this.edgeFlowEnabled=!this.edgeFlowEnabled;
        if(this.edgeFlowEnabled) this.startEdgeFlow(); else this.stopEdgeFlow();
      },
      applyFocus(nodeIds,edgeIds){
        if(!this.cy)return; this.cy.elements().removeClass('highlight focus faded');
        const nodes=this.cy.nodes().filter(n=>nodeIds.includes(n.id()));
        const edges=this.cy.edges().filter(e=>edgeIds.includes(e.id()));
        nodes.addClass('focus'); edges.addClass('focus');
        const visible=nodes.add(edges); if(visible.length===0) return;
        this.cy.elements().not(visible).addClass('faded');
      },
      nodeThoughts(){
        const node=this.selectedNode; if(!node||node.type!=="member") return [];
        const entries=[...this.llmEntries,...this.logEntries];
        return entries.filter(e=>e.member===node.name||e.worker===node.name).slice(-12).reverse();
      },
      timelineEvents(){
        const events=Array.isArray(this.replayEvents)?this.replayEvents:[];
        return events.map((event,index)=>({
          id:"replay-"+index+"-"+(event.kind||"event"),
          type:String(event.kind||"event"),
          timestamp:event.ts,
          actor:"",
          title:String(event.label||""),
          meta:[event.detail].filter(Boolean),
          isLast:index===events.length-1,
        }));
      },
      timelineEventBadge(event){
        const labels={project_created:"Project",contract_declared:"Contract",work_opened:"Work",work_closed:"Work",wp_written:"WP",solved:"Complete",completed:"Complete",
          operator_hint:"Hint",flag_accepted:"Flag",flag_rejected:"Reject",platform_receipt:"Receipt",member_claim:"Claim",work_proposal:"Proposal",
          goal_proven:"Proof",evidence_recorded:"Evidence",finding_recorded:"Finding",finding_rejected:"Reject"};
        return labels[event.type] || String(event.type||"event").replace(/_/g," ").toUpperCase();
      },
      timelineEventBadgeClass(event){
        const classes={project_created:"bg-slate-100 text-slate-600",contract_declared:"bg-brand-50 text-brand-700",work_opened:"bg-violet-50 text-violet-700",work_closed:"bg-violet-50 text-violet-700",wp_written:"bg-blue-50 text-blue-700",solved:"bg-emerald-50 text-emerald-700",completed:"bg-emerald-50 text-emerald-700",operator_hint:"bg-amber-50 text-amber-700",flag_accepted:"bg-emerald-50 text-emerald-700",flag_rejected:"bg-rose-50 text-rose-700",platform_receipt:"bg-sky-50 text-sky-700"};
        return classes[event.type] || "bg-slate-100 text-slate-600";
      },
      timelineEventDotClass(event){
        const dots={project_created:"bg-slate-400",contract_declared:"bg-brand-400",work_opened:"bg-violet-300",work_closed:"bg-violet-400",wp_written:"bg-blue-400",solved:"bg-emerald-500",completed:"bg-emerald-500",operator_hint:"bg-amber-400",flag_accepted:"bg-emerald-400",flag_rejected:"bg-rose-400",platform_receipt:"bg-sky-400"};
        return dots[event.type] || "bg-slate-300";
      },
  };
}

const CTF_RESULT_LABELS = {
  supported:'证据支持',
  contradicted:'存在反证',
  insufficient:'证据不足',
  not_applicable:'不适用',
};

const CTF_RESULT_CLASSES = {
  supported:'bg-emerald-50 text-emerald-700',
  contradicted:'bg-rose-50 text-rose-700',
  insufficient:'bg-amber-50 text-amber-700',
  not_applicable:'bg-slate-100 text-slate-600',
};

const CTF_WORK_LABELS = {open:'待领取', claimed:'进行中', done:'已完成', dropped:'已放弃'};
