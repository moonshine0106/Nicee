// Compiled only in disposable test builds. No UI prompts or arbitrary project paths.
(async () => {
 const api=window.niceDesktop, wait=ms=>new Promise(r=>setTimeout(r,ms));
 const log=(step,data={})=>window.mygo.call("Host.Probe",step,data);
 const pin="openkodo/deepseek-v4.1-flash-1214";
 const ref=c=>({candidate_id:c.candidate_id,candidate_head_sha:c.candidate_head_sha});
 const handle=m=>m.summary.mission_handle;
 const candidate=m=>m.workflow_run.candidates.at(-1);
 let phase="load",mode="",ws="",last="";
 function ok(r){if(!r||r.error||r.ok===false)throw Error(JSON.stringify(r?.error||"empty").slice(0,460));return r}
 function need(v,s){if(!v)throw Error(s)}
 const detail=async id=>ok(await api.getMissionDetail(id)).mission;
 async function mergeCandidate(id,c){
   if(mode==="merge"||mode==="goMerge"){
    phase="merge";
    need(c.pending_merge_confirmation,"no ready-to-merge snapshot");
    const s=c.pending_merge_confirmation;
    const req={mission_handle:id};
    for(const key of ["mission_id","candidate_id","owner_generation","receipt_id","binding_snapshot_sha256","target_base_commit_sha","candidate_ref","reviewed_candidate_sha","target_ref","old_target_sha","diff_sha256","gate_receipt_ids_sha256"])req[key]=s[key];
    const stale=await api.confirmWorkflowCandidateMerge({...req,reviewed_candidate_sha:"0".repeat(40)});
    need(!stale.ok,"stale merge accepted");
    await log("staleMerge",{code:stale.error?.code});
    const result=ok(await api.confirmWorkflowCandidateMerge(req));
    const now=candidate(await detail(id));
    await log("merged",{reported:result.merged,status:now?.status,cancelled:result.cancelled});
    need(now?.status==="merged","not merged");
    need(!(await api.confirmWorkflowCandidateMerge(req)).ok,"duplicate merge accepted");
   }

 }
 async function checkpoint(m,n){
    const req={mission_handle:handle(m),owner_generation:m.summary.owner_generation,node_id:n.node_id,attempt_no:n.attempt_no,action:"continue"};
    const stale=await api.confirmWorkflowCheckpoint({...req,owner_generation:req.owner_generation+1});
    need(!stale?.ok,"expired checkpoint accepted");
    const reply=ok(await api.confirmWorkflowCheckpoint(req));
    await log("checkpoint",{stale:stale.error?.code,gen:req.owner_generation,node:n.node_id});
 }
 async function follow(id,pause){
   phase="workflow";
   for(let i=0;i<290;i++){
    const m=await detail(id),r=m.workflow_run;
    const snap={id,status:r.status,generation:m.summary.owner_generation,nodes:r.nodes.map(n=>[n.node_id,n.status,n.error_code,n.error_message?.slice(0,175)]),candidates:r.candidates.map(c=>[c.status,c.web?.status,c.web?.errors])};
    if(last!==JSON.stringify(snap)){await log("progress",snap);last=JSON.stringify(snap)}
    if(r.status==="completed")return m;
    const waiting=r.nodes.find(n=>n.status==="awaiting_human"&&n.kind==="plan");
    if(waiting){
     if(pause)return m;
     await checkpoint(m,waiting);
    }else if(["failed","cancelled","paused_for_human"].includes(r.status)||m.pending_approval)throw Error("workflow paused: "+m.summary.pause_reason);
    await wait(1350);
   }
   throw Error("timeout");
 }
 async function evidence(m){
   const c=candidate(m),r=m.workflow_run;
   need(c?.web?.status==="passed"&&c.web.steps?.length>0&&c.web.steps.every(s=>s.status==="passed"),"web acceptance incomplete");
   const stale=await api.webResult(handle(m),c.candidate_id,"image","0".repeat(40));
   need(stale?.error?.code==="STALE_VERSION","stale evidence accepted");
   for(const action of ["beforeImage","image"]){
    const {image}=ok(await api.webResult(handle(m),c.candidate_id,action,c.candidate_head_sha));
    await log(action,{image});
   }
   await log("web",{id:handle(m),...ref(c),state:c.status,steps:c.web.steps.length,mergeReady:!!c.pending_merge_confirmation,delivery:r.delivery_mode});
 }
 const goal="请只修改当前静态网页 index.html，保留文案、样式和 ID。完成一次按钮点击后次数加一，清零按钮恢复为 0。用原生内联 JS 和 localStorage 保存次数，刷新后保持。不要添加文件。\n网页步骤：点击 #finish；检查 #summary 包含「已完成 1 次」；点击 #reset；检查 #summary 包含「已完成 0 次」；点击 #finish；刷新；检查 #summary 包含「已完成 1 次」";
 const next="继续改刚才的复习小站，保留原来的累加、清零和刷新记忆。只改 index.html，在清零右边加一个 ID 为 minus 的按钮，文案“减一次”。每次点击减 1，最低为 0，刷新后也要保持。\n网页步骤：点击 #minus；检查 #summary 包含「已完成 0 次」；点击 #finish；点击 #finish；检查 #summary 包含「已完成 2 次」；点击 #minus；刷新；检查 #summary 包含「已完成 1 次」；点击 #reset；检查 #summary 包含「已完成 0 次」；点击 #finish；检查 #summary 包含「已完成 1 次」";
 try{
   mode=await log("mode");
   await log("loaded",{mode});
   for(let n=0;n<250&&!document.querySelector(".goal-composer .btn-primary-pill");n++)await wait(50);
   need(document.querySelector(".goal-composer .btn-primary-pill"),"React not ready");
   phase="bind";
   const workspace=ok(await api.selectWorkspaceDialog("open")).workspace;
   ws=workspace.workspace_handle;
   need(ws&&workspace.git_isolation_ok&&workspace.target_branch==="main","workspace not isolated");
   const history=ok(await api.listMissions(ws)).missions;
   await log("bound",{history:history.map(i=>[i.mission_handle,i.status,i.parent_mission_id]),branch:workspace.target_branch});
   const policy=ok(await api.getProjectPolicy(ws));
   need(!policy.policy,"unexpected existing grant");
   const base=history.find(m=>!m.parent_mission_id),child=history.find(m=>m.parent_mission_id);
   const first=base?.mission_handle;
   if(mode==="goResume"||mode==="goRead"||mode==="goMerge"){
     need(first&&!child,"missing single mission");
     const old=await detail(first);
     if(mode==="goResume"){
       const models=ok(await api.discoverModels(ws,false)).discovery.models_catalog;
       need(models.length===1&&models.every(m=>m.native_model===pin&&m.available),"OpenKodo unavailable");
       await log("reopened",{id:first,status:old.workflow_run.status,gen:old.summary.owner_generation});
     }
     const m=mode==="goResume"?await follow(first,false):old;
     const c=candidate(m);
     const bill=ok(await api.getProjectBill(first)).bill;
     await log("recovered",{inputs:!!m.workflow_run.inputs,id:first,generation:m.summary.owner_generation,
       gate:m.workflow_run.gate_source,head:c?.candidate_head_sha,ready:!!c?.pending_merge_confirmation,
       modelCalls:bill.current.calls,totalCalls:bill.project.calls,tokens:bill.current.measured_tokens,status:c?.status});
     need(m.workflow_run.inputs&&bill.current.calls>=3&&bill.current.calls===bill.project.calls,"billing or attachment");
     if(mode==="goMerge")await mergeCandidate(first,c);
     else need(mode==="goRead"?c.status==="merged":c?.pending_merge_confirmation,"missing review or merge");
     return await log("complete",{id:first,head:c.candidate_head_sha});
   }
   if(mode==="general"||mode==="goPlan"){
     need(!history.length,"duplicate live launch");
     const models=ok(await api.discoverModels(ws,false)).discovery.models_catalog;
     need(models.length===1&&models.every(m=>m.native_model===pin&&m.available),"OpenKodo 1214 unavailable");
     phase="route";
     const request={workspace_handle:ws,allow_write:true,goal:"只修改已有 cards.json 文件，保留 subject，按附件中的要求更新 minutes 和 done。使用 UTF-8 合法 JSON，保留这三个字段，不要新增其他文件。无需执行测试命令，Nice 已配置自动验收。",pause_after_plan_approved:mode==="goPlan",gate_kind:"custom",gate_commands:[await log("fixtureCommand")]};
     const graph=ok(await api.previewWorkflowRoute(request)).route.workflow;
     await log("route",{delivery:graph.delivery_mode,nodes:graph.nodes.map(n=>[n.kind,n.model.native_model,n.execution_mode])});
     need(graph.delivery_mode==="confirm"&&graph.nodes.every(n=>n.model.native_model===pin),"unexpected route");
     phase="launch";
     const attachments=[{name:"study.txt",mime:"text/plain",data:btoa("Set minutes to the number 27. Set done to the boolean true.")}];
     const launched=ok(await api.launchMission({...request,attachments,workflow:graph,workflow_source:"auto_route",enforce_generated_policy:true})).mission;
     const m=await follow(handle(launched),mode==="goPlan"),c=candidate(m);
     if(mode==="goPlan"){
       need(m.workflow_run.nodes.some(n=>n.kind==="plan"&&n.status==="awaiting_human"),"no checkpoint");
       return await log("complete",{checkpoint:true,id:handle(m),generation:m.summary.owner_generation});
     }
     await log("general",{inputs:!!m.workflow_run.inputs,gate:m.workflow_run.gate_source,mergeReady:!!c?.pending_merge_confirmation,head:c?.candidate_head_sha});
     need(m.workflow_run.inputs&&c?.pending_merge_confirmation,"evidence missing");
     return await log("complete",{id:handle(m),head:c.candidate_head_sha});
   }
   if(mode==="plan"){
    need(!history.length,"duplicate launch");
    phase="model";
    const models=ok(await api.discoverModels(ws,false)).discovery.models_catalog;
    need(models.length&&models.every(m=>m.native_model===pin&&m.available),"OpenKodo unavailable");
    phase="route";
    const request={workspace_handle:ws,allow_write:true,goal,gate_kind:"web",pause_after_plan_approved:true,gate_commands:[]};
    const graph=ok(await api.previewWorkflowRoute(request)).route.workflow;
    await log("route",{delivery:graph.delivery_mode,nodes:graph.nodes.map(n=>[n.kind,n.model.native_model,n.execution_mode,n.pause_after_complete])});
    need(graph.delivery_mode==="confirm"&&graph.nodes.every(n=>n.model.native_model===pin),"unexpected route");
    phase="launch";
    const launched=ok(await api.launchMission({...request,workflow:graph,workflow_source:"auto_route",enforce_generated_policy:true})).mission;
    const m=await follow(handle(launched),true);
    need(m.workflow_run.nodes.some(n=>n.kind==="plan"&&n.status==="awaiting_human"),"no checkpoint");
    return await log("complete",{checkpoint:true,id:handle(m)});
   }
   need(first,"missing first mission");
   if(mode==="read")return await log("complete",{status:(await detail(first)).workflow_run.status});
   if(mode==="resume"){
    const previous=await detail(first);
    await log("reopened",{status:previous.workflow_run.status,gen:previous.summary.owner_generation});
    const m=await follow(first,false);
    await evidence(m);
    return await log("complete",{resumed:true,id:first});
   }
   let parent=await detail(first),c1=candidate(parent);
   need(c1&&parent.workflow_run.status==="completed","base incomplete");
   if(parent.workflow_run.inputs&&["iterate","merge","inspect"].includes(mode)){
     let current;
     if(mode==="iterate"){
       phase="iteration";
       need(!child&&history.length===1,"duplicate iteration");
       const text="继续整理刚才的 cards.json 文件，保留全部三个字段和值，只把 JSON 格式化成每层两个空格缩进的多行形式，按 subject、minutes、done 排列，每个字段单独一行，末尾保留一个换行。不要修改其它文件。";
       const source=ref(c1),gen=parent.summary.owner_generation;
       const p=ok(await api.previewIteration(first,gen,text,{source,policies:{}})).preview;
       const choice={source,policies:{},route:"auto",token:p.token};
       need(choice.token,"missing iteration token");
       const stale=await api.previewIteration(first,gen,text,{source:{...source,candidate_head_sha:"0".repeat(40)},policies:{}});
       need(stale&&!stale.ok,"stale source accepted");
       await log("iteration",{source,stale:stale.error?.code,route:p.recommended});
       const launched=ok(await api.submitWish(first,gen,text,null,choice)).mission;
       current=await follow(handle(launched),false);
     }else{
       need(child,"missing child");
       current=await detail(child.mission_handle);
     }
     const id=handle(current),c=candidate(current);
     const changes=ok(await api.getVersionFileChanges({mission_handle:first,...ref(c1)},{mission_handle:id,...ref(c)})).changes;
     need(changes.length===1&&changes[0].path==="cards.json","wrong changes");
     const bill=ok(await api.getProjectBill(id)).bill;
     await log("compare",{changes,billFields:Object.keys(bill),mergeReady:!!c.pending_merge_confirmation});
     if(mode==="iterate")need(c.pending_merge_confirmation,"missing review");
     if(mode==="merge") await mergeCandidate(id,c);
     if(mode==="inspect"){
       need(c.status==="merged","merge not persisted");
       document.querySelector(".goal-composer .btn-primary-pill")?.click();
       await wait(1200);
       const historyVisible=document.body.innerText.includes("cards.json");
       document.querySelector(".nice-project-button")?.click();await wait(300);
       const panel=!!document.querySelector("dialog.nice-project[open] form");
       const legacy=!!document.querySelector("dialog.nice-project[open] .legacy-history");
       document.querySelector("dialog.nice-project[open] .close")?.click();
       document.querySelector("[data-studio-action=compose]")?.click();
       await wait(250);
       const tools=[...document.querySelectorAll(".goal-composer .composer-tool")];
       const attachments=tools.some(b=>b.textContent.includes("附件")&&!b.hidden);
       tools.find(b=>b.textContent.includes("网页验收"))?.click();
       await wait(120);
       const gates=[...document.querySelectorAll("details[open] .gate-choice button")];
       const active=i=>gates[i]?.getAttribute("aria-pressed")==="true";
       const web=active(0);
       gates[1]?.click();await wait(70); const auto=active(1);
       gates[2]?.click();await wait(70); const custom=active(2);
       document.querySelector(".gate-toolbar button")?.click();await wait(80);
       const input=!!document.querySelector(".gate-rows .gate-arg-input");
       const counts={current:bill.current.calls,lineage:bill.lineage.calls,project:bill.project.calls,tasks:bill.lineage.tasks};
       await log("ui",{historyVisible,panel,legacy,attachments,web,auto,custom,input,counts});
       need(historyVisible&&panel&&legacy&&attachments&&web&&auto&&custom&&input,"UI incomplete");
       need(counts.current===3&&counts.lineage===6&&counts.project===6&&counts.tasks===2,"billing mismatch");
     }
     return await log("complete",{id,mode,head:c.candidate_head_sha});
   }
   let current;
   if(mode==="iterate"){
    phase="iteration";
    need(!child&&history.length===1,"duplicate iteration");
    const source=ref(c1),gen=parent.summary.owner_generation;
    const preview=ok(await api.previewIteration(first,gen,next,{source,policies:{}})).preview;
    const choice={source,policies:{},route:"auto",token:preview.token};
    need(choice.token,"missing iteration token");
    const stale=await api.previewIteration(first,gen,next,{source:{...source,candidate_head_sha:"0".repeat(40)},policies:{}});
    need(stale&&!stale.ok,"stale source accepted");
    await log("iteration",{source,stale:stale.error?.code,route:preview.recommended});
    const launched=ok(await api.submitWish(first,gen,next,null,choice)).mission;
    current=await follow(handle(launched),false);
   }else{
    need(child,"missing child");
    current=await detail(child.mission_handle);
   }
   if(mode==="recheck"||mode==="review"){
     phase="webRecheck";
     const id=handle(current),old=candidate(current),head=old.candidate_head_sha;
     const req={mission_handle:id,candidate_id:old.candidate_id};
     if(mode==="recheck"){
       need(!old.pending_merge_confirmation,"incomplete evidence still allowed a merge");
       ok(await api.runWorkflowCandidateGates(req));
       current=await detail(id);
       await log("rechecked",{sameSHA:candidate(current).candidate_head_sha===head,stepCount:candidate(current).web?.steps?.length});
     }
     need(candidate(current).candidate_head_sha===head&&candidate(current).web?.steps?.length===12,"missing raw browser steps");
     await evidence(current);
     if(mode==="review"){
       phase="review";
       ok(await api.runWorkflowCandidateReview({...req,reviewer_provider:"deepseek_harness",reviewer_model:pin,reasoning_level:"high"}));
       current=await detail(id);
       need(candidate(current).pending_merge_confirmation,"review did not authorize merging");
     }
   }
   phase="compare";
   await evidence(current);
   const c=candidate(current),id=handle(current);
   const changes=ok(await api.getVersionFileChanges({mission_handle:first,...ref(c1)},{mission_handle:id,...ref(c)})).changes;
   need(changes.some(f=>f.path==="index.html"),"no file change");
   const bill=ok(await api.getProjectBill(id)).bill;
   await log("compare",{changes,billFields:Object.keys(bill)});
   if(mode==="merge")await mergeCandidate(id,c);
   if(mode==="inspect"){
    phase="inspect";
    need(c.status==="merged","merge not retained");
    document.querySelector(".goal-composer .btn-primary-pill")?.click();
    await wait(1300);
    const ui={shots:[...document.images].filter(i=>i.naturalWidth&&i.src.startsWith("data:image/jpeg;")).length,
       projectButton:!!document.querySelector(".nice-project-button"),rendered:document.body.innerText.includes("复习小站")};
    document.querySelector(".nice-project-button")?.click();await wait(400);
    ui.panel=!!document.querySelector("dialog.nice-project[open] form");
    await log("ui",ui);
    need(ui.panel&&ui.rendered&&ui.shots===2,"UI verification failed");
   }
   await log("complete",{id,mode,head:c.candidate_head_sha});
 }catch(e){await log("error",{phase,message:String(e).slice(0,500)})}
})();
