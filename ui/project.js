// Keep permission changes in the trusted desktop page. The backend checks
// the selected workspace, branch, expiry and signed record again at launch.
(() => {
  "use strict";
  let current, dialog;
  const button = document.createElement("button");
  const gateLabels = Object.freeze({web:"内置网页检查", none:"只读任务", custom:"固定验收命令"});
  button.type = "button";
  button.className = "nice-project-button";
  button.textContent = "项目权限";
  button.hidden = true;

  function updateButton() {
    button.hidden = !current;
    button.disabled = current?.busy === true;
    button.textContent = current?.policy ? "项目已授权" : "项目权限";
    button.title = current?.issue || "查看项目权限与有效期";
  }
  async function refresh(state) {
    let res;
    try { res = await window.niceDesktop.getProjectPolicy(state.ws.workspace_handle); }
    catch { res = null; }
    if (current !== state) return;
    state.issue = res?.ok ? "" : res?.error?.message || "权限状态读取失败，请重新绑定。";
    if (!state.issue) {
      state.policy = res.policy || null;
      state.history = res.policies || [];
      state.branch = res.target_branch ?? state.ws.target_branch;
    }
    updateButton();
  }
  async function bind(ws) {
    dialog?.close();
    const state = current = {ws, history:[], busy:true};
    updateButton();
    await refresh(state);
    state.busy = false;
    updateButton();
  }
  function matchingPolicyID(policy, request) {
    if (!policy?.policy_id) return;
    const kind = request.allow_write === false ? "none" : request.gate_kind ||
      (request.gate_source === "auto" ? "auto" : request.gate_commands?.length ? "custom" : "web");
    if (kind === "auto") return;
    if (policy.gate_kind !== kind) return;
    if (kind === "custom") {
      const frozen = policy.frozen_gate_commands.map(gate => gate.argv);
      if (!Array.isArray(request.gate_commands) || JSON.stringify(frozen) !== JSON.stringify(request.gate_commands)) return;
    }
    return policy.policy_id;
  }
  async function launch(req) {
    const state = current;
    const failure = message => ({ok:false,error:{code:"PROJECT_POLICY_CHANGED",message}});
    if (!state || state.ws.workspace_handle !== req?.workspace_handle || state.busy)
      return failure("请等项目权限读取完成后再启动。");
    const expected = matchingPolicyID(state.policy, req);
    await refresh(state);
    if (current !== state || state.issue || expected !== matchingPolicyID(state.policy, req))
      return failure(state.issue || "项目权限有变化，请查看当前权限后再启动。");
    const launchRequest = {...req};
    delete launchRequest.project_policy_id;
    if (expected) launchRequest.project_policy_id = expected;
    return launchRequest;
  }

  function argvRows(text, label, maxRows, maxArgs) {
    const lines = text.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
    if (lines.length > maxRows) throw new Error(`${label}最多填写 ${maxRows} 行。`);
    return lines.map((line, index) => {
      let args;
      try { args = JSON.parse(line); } catch { args = null; }
      if (!Array.isArray(args) || !args.length || args.length > maxArgs ||
          args.some(arg => typeof arg !== "string" || arg.includes("\0")) || !args[0].trim()) {
        throw new Error(`${label}第 ${index + 1} 行需要一个有效的 JSON 参数数组。`);
      }
      return args;
    });
  }

  button.addEventListener("click", async () => {
    const state=current;
    if (!state || state.busy || dialog?.open) return;
    state.busy=true;
    updateButton();
    await refresh(state);
    state.busy=false;
    updateButton();
    if (current!==state) return;
    const panel=dialog=document.createElement("dialog");
    panel.className="nice-project";
    panel.setAttribute("aria-labelledby","nice-permissions");
    panel.innerHTML=`
      <header><h2 id="nice-permissions">项目权限</h2><button type="button" aria-label="关闭" class="close">×</button></header>
      <p class="scope"></p>
      <form>
        <p class="state"></p>
        <label>可授权写入的文件范围<textarea required rows="3" name="paths" placeholder="index.html&#10;assets/**"></textarea></label>
        <small>每行一个项目内的相对路径或匹配规则，最多 32 行。范围外的操作不享受这份授权。</small>
        <fieldset class="policy-gates">
          <legend>任务验收</legend>
          <label>门禁类型<select name="gateKind"><option value="web">内置网页检查</option><option value="custom">固定验收命令</option><option value="none">只读任务（无门禁）</option></select></label>
          <label class="policy-custom-gates" hidden>固定验收命令<textarea rows="3" name="gates" spellcheck="false" placeholder='["pytest","-q"]'></textarea>
            <small>每行一个 JSON 参数数组。新任务的命令及参数需要逐项匹配。</small>
          </label>
          <label class="policy-prefixes">命令前缀（可留空）<textarea rows="2" name="prefixes" spellcheck="false" placeholder='["pytest"]'></textarea>
            <small>每行一个 JSON 参数数组。执行命令时仍需单独确认。</small>
          </label>
        </fieldset>
        <div class="limits">
          <label>每个任务调用上限<input type="number" name="calls" min="1" max="64" value="16" required></label>
          <label>并发上限<input type="number" name="parallel" min="1" max="4" value="2" required></label>
          <label>有效期<select name="hours"><option value="1">1 小时</option><option value="8" selected>8 小时</option><option value="24">24 小时</option><option value="168">7 天</option></select></label>
        </div>
        <p class="terms">同一项目和分支中，只有验收设置匹配的新任务会使用这份授权。受保护路径和合并仍需确认。</p>
        <details><summary>授权记录</summary><ul></ul></details>
        <details class="legacy-history">
          <summary>查看原版任务记录</summary>
          <small>只读查看当前项目最近 100 条任务。旧版权限和未完成的操作不会导入。</small>
          <p role="status"></p><ol></ol>
        </details>
        <p role="status" class="feedback"></p>
        <footer><button class="back" type="button">关闭</button><button type="submit" class="apply"></button></footer>
      </form>`;
    const q=s=>panel.querySelector(s), form=q("form"), f=form.elements;
    const feedback=q(".feedback"), submit=q(".apply");
    const legacy=q(".legacy-history");
    legacy.addEventListener("toggle", async () => {
      if (!legacy.open || legacy.dataset.pending || legacy.dataset.ready) return;
      const message=legacy.querySelector("p"), list=legacy.querySelector("ol");
      message.textContent="正在读取本机记录…";
      legacy.dataset.pending="yes";
      try {
        const result=await window.niceHost.call("legacyHistory", [state.ws.workspace_handle]);
        if (current!==state || !panel.open) return;
        if (!result?.ok || !Array.isArray(result.missions)) {
          message.textContent=result?.error?.message || "读取失败。请关闭旧版再试。";
          return;
        }
        list.replaceChildren();
        const status={completed:"已完成",failed:"失败",running:"运行中",aborted:"已终止",cancelled:"已取消",paused:"已暂停"};
        for (const item of result.missions) {
          const li=document.createElement("li");
          li.textContent=[String(item.updated_at || item.created_at || "").slice(0,10),status[item.status] || item.status,item.title || item.mission_id].filter(Boolean).join(" · ");
          list.append(li);
        }
        message.textContent=result.has_more ? "已显示最近 100 条" : result.missions.length ? "" : "当前项目暂无原版记录。";
        legacy.dataset.ready="yes";
      } catch { message.textContent="未能读取原版记录。"; }
      finally { delete legacy.dataset.pending; }
    });
    function updateGateInput() {
      const usesCustom = f.gateKind.value === "custom";
      q(".policy-custom-gates").hidden = !usesCustom;
      f.gates.required = usesCustom && !f.gates.readOnly;
    }
    f.gateKind.onchange = updateGateInput;
    function render(){
      const policy=state.policy;
      const fmt=s=>new Date(s).toLocaleString("zh-CN",{hour12:false});
      q(".scope").textContent=state.ws.repo_label+"  /  "+(state.branch || "未检出分支");
      q(".state").textContent=policy ? "已授权，有效至 "+fmt(policy.expires_at)+"。":"当前按默认权限运行任务。";
      f.paths.value=policy?.allowed_write_globs.join("\n") || "";
      f.gateKind.value=policy?.gate_kind || "web";
      f.gates.value=(policy?.frozen_gate_commands || []).map(gate => JSON.stringify(gate.argv)).join("\n");
      f.prefixes.value=(policy?.allowed_command_prefixes || []).map(row => JSON.stringify(row)).join("\n");
      f.calls.value=policy?.max_calls_per_mission ?? 16;
      f.parallel.value=policy?.max_concurrency ?? 2;
      f.hours.parentElement.hidden=!!policy;
      for(const el of [f.paths,f.gates,f.prefixes])el.readOnly=!!policy;
      for(const el of [f.gateKind,f.calls,f.parallel,f.hours])el.disabled=!!policy;
      updateGateInput();
      submit.textContent=policy ? "撤销授权":"核对并签署";
      submit.disabled=!!state.issue || !state.branch;
      submit.classList.toggle("danger",!!policy);
      const list=q("ul");list.replaceChildren();
      q("details").hidden=!state.history.length;
      for(const item of state.history){
        const row=document.createElement("li");
        const status=item.revoked_at?"已撤销":item.currently_valid?"有效":"已失效";
        row.textContent=[item.target_branch,gateLabels[item.gate_kind],status,fmt(item.signed_at),item.allowed_write_globs.join("、")].filter(Boolean).join(" · ");
        list.append(row);
      }
      feedback.textContent=state.issue || "";
    }
    q(".close").onclick=q(".back").onclick=()=>panel.close();
    panel.onclose=()=>panel.remove();
    form.onsubmit=async event=>{
      event.preventDefault();
      if(state!==current||state.busy||state.issue||!state.branch)return;
      const handle=state.ws.workspace_handle;
      const paths=[...new Set(f.paths.value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean))];
      if(!state.policy && (!paths.length||paths.length>32)){feedback.textContent="请填写 1 到 32 个路径规则。";return}
      let terms;
      if (!state.policy) {
        try {
          const gateKind = f.gateKind.value;
          const gates = gateKind === "custom" ? argvRows(f.gates.value, "固定验收命令", 20, 64) : [];
          if (gateKind === "custom" && !gates.length) throw new Error("请填写至少一条固定验收命令。");
          terms = {workspace_handle:handle,target_branch:state.branch,
            allowed_write_globs:paths,max_calls_per_mission:+f.calls.value,max_concurrency:+f.parallel.value,
            expires_at:new Date(Date.now()+(+f.hours.value)*3600000).toISOString(),allow_network:false,auto_merge_local:false,
            gate_kind:gateKind,gate_commands:gates,allowed_command_prefixes:argvRows(f.prefixes.value, "命令前缀", 32, 16)};
        } catch (error) {
          feedback.textContent=error.message;
          return;
        }
      }
      state.busy=submit.disabled=true;
      updateButton();
      try{
        const res=state.policy?
          await window.niceDesktop.revokeProjectPolicy({workspace_handle:handle,policy_id:state.policy.policy_id,reason:"从 MyGo 项目权限面板撤销"}):
          await window.niceDesktop.signProjectPolicy(terms);
        if(current!==state)return;
        if(!res?.ok||res.cancelled){feedback.textContent=res?.cancelled?"已取消，权限未变。":res?.error?.message||"权限更新失败。";return}
        await refresh(state);
        if(current===state)render();
      }catch{
        if(current===state)feedback.textContent="权限更新失败，请重新读取项目权限。";
      }finally{
        state.busy=false;
        submit.disabled=!!state.issue || !state.branch;
        updateButton();
      }
    };
    render();
    document.body.append(panel);
    panel.showModal();
  });
  Object.defineProperty(window,"niceProjectControls",{value:Object.freeze({bind,button,launch})});
})();
