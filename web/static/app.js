// DeepSearch_Flow · 极简三栏 Trace 工作台（零构建原生 JS + SSE）
const state = {
  overview: null,
  selectedRunId: "",
  detail: null,
  selectedSeq: null,
  filter: "all",
  leftTab: "runs",
  rightTab: "detail",
  sse: null,
};

const $ = (id) => document.getElementById(id);

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtMs(ms) {
  if (ms === null || ms === undefined) return "—";
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function fmtTok(n) {
  if (!n) return "0";
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

function statusBadge(status) {
  const map = {
    completed: ["b-ok", "完成"],
    running: ["b-run", "运行中"],
    queued: ["b-muted", "队列中"],
    stopped: ["b-warn", "已停止"],
    budget_exhausted: ["b-warn", "预算熔断"],
    failed: ["b-err", "异常"],
    ok: ["b-ok", "OK"],
    warn: ["b-warn", "注意"],
    error: ["b-err", "错误"],
    empty: ["b-muted", "0条"],
    muted: ["b-muted", "存档"],
  };
  const [cls, label] = map[status] || ["b-muted", status || "—"];
  return `<span class="badge ${cls}">${esc(label)}</span>`;
}

function agentBadge(agent) {
  if (!agent) return "";
  if (agent.startsWith("explorer")) return `<span class="badge b-exp">EXP</span>`;
  if (agent.startsWith("verifier")) return `<span class="badge b-ver">VER</span>`;
  if (agent === "system") return `<span class="badge b-muted">SYS</span>`;
  return `<span class="badge b-muted">LEAD</span>`;
}

async function fetchJSON(url, opts) {
  const res = await fetch(url, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  return data;
}

async function loadOverview() {
  const data = await fetchJSON("/api/overview");
  state.overview = data;

  $("chip-lead").textContent = `Lead: ${data.models.lead}`;
  $("chip-flash").textContent = `Flash: ${data.models.flash}`;

  const sel = $("qid-select");
  const prevVal = sel.value;
  sel.innerHTML = data.matrix
    .map((m) => `<option value="${esc(m.question_id)}">${esc(m.question_id)} · ${esc(m.question.slice(0, 14))}…</option>`)
    .join("");
  if (prevVal) sel.value = prevVal;
  else if (data.matrix.some((m) => m.question_id === "Q4")) sel.value = "Q4";

  const isRun = Boolean(data.batch && data.batch.running);
  $("btn-stop").disabled = !isRun;
  $("btn-run").disabled = isRun;
  $("btn-eval").disabled = isRun;
  const dot = $("batch-status");
  if (isRun) {
    dot.textContent = `运行中 ${data.batch.done}/${data.batch.total} · ${data.batch.label}`;
    dot.classList.add("running");
  } else {
    dot.textContent = `空闲 · 已评 ${data.stats.passed}/${data.stats.evaluated}`;
    dot.classList.remove("running");
  }

  renderLeftRuns();
  renderLeftMatrix();
}

function renderLeftRuns() {
  const el = $("left-runs-view");
  const runs = state.overview?.runs || [];
  if (!runs.length) {
    el.innerHTML = `<div class="inspector-body muted-empty">暂无运行记录。点右上角“运行 / 重跑”即可开始。</div>`;
    return;
  }
  el.innerHTML = runs
    .map((r) => {
      const em = r.exact_match === true ? `<span class="badge b-ok">EM ✓</span>`
        : r.exact_match === false ? `<span class="badge b-err">EM ✗</span>` : "";
      const resumeTag = r.parent_run_id ? `<span class="badge b-muted">续跑</span>` : "";
      const active = r.run_id === state.selectedRunId ? "active" : "";
      return `
        <div class="run-card ${active}" data-run-id="${esc(r.run_id)}">
          <div class="run-card-top">
            <span class="run-card-id">${esc(r.question_id || "custom")} ${resumeTag}</span>
            <span>${em} ${statusBadge(r.status)}</span>
          </div>
          <div class="run-card-q">${esc(r.question)}</div>
          <div class="run-card-meta">
            <span>${fmtMs(r.elapsed_ms)}</span>
            <span>${fmtTok(r.tokens?.total_tokens)} tok</span>
            <span>${r.subagent_runs || 0} sub</span>
            ${r.source_error_events ? `<span style="color:var(--warn)">⚠${r.source_error_events}</span>` : ""}
          </div>
        </div>
      `;
    })
    .join("");
  el.querySelectorAll(".run-card").forEach((card) => {
    card.addEventListener("click", () => selectRun(card.dataset.runId));
  });
}

function renderLeftMatrix() {
  const el = $("left-matrix-view");
  const data = state.overview;
  if (!data) return;
  const st = data.stats;
  const baseRuns = data.baseline?.runs?.length || 0;
  el.innerHTML = `
    <div class="matrix-summary">
      <div class="kpi"><div class="kpi-val">${st.passed}/${st.evaluated}</div><div class="kpi-lbl">准精确匹配</div></div>
      <div class="kpi"><div class="kpi-val">${st.citation_ok}/${st.evaluated}</div><div class="kpi-lbl">引用有效</div></div>
      <div class="kpi"><div class="kpi-val">${st.total_questions}</div><div class="kpi-lbl">验收题总数</div></div>
    </div>
    ${data.matrix
      .map((m) => {
        const l = m.latest;
        const badge = !l
          ? `<span class="badge b-muted">未跑</span>`
          : l.exact_match === true
          ? `<span class="badge b-ok">✓ ${fmtMs(l.elapsed_ms)}</span>`
          : l.exact_match === false
          ? `<span class="badge b-err">✗ ${esc(l.failure_category || "wrong")}</span>`
          : statusBadge(l.status);
        return `
          <div class="matrix-row" data-qid="${esc(m.question_id)}" data-run-id="${esc(l?.run_id || "")}">
            <strong>${esc(m.question_id)}</strong>
            <span style="font-size:12px;color:var(--text-secondary);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(m.question)}</span>
            <span>${badge}</span>
          </div>
        `;
      })
      .join("")}
    <div class="baseline-note">
      旧基线对照（DeepSearch_Agent/runs 只读）：检测到 <strong>${baseRuns}</strong> 条历史记录元数据。缺失字段不作补造，后续跑满 11 题可在此直接横比。
    </div>
  `;
  el.querySelectorAll(".matrix-row").forEach((row) => {
    row.addEventListener("click", () => {
      if (row.dataset.runId) selectRun(row.dataset.runId);
      else $("qid-select").value = row.dataset.qid;
    });
  });
}

async function selectRun(runId) {
  state.selectedRunId = runId;
  state.selectedSeq = null;
  if (state.sse) {
    state.sse.close();
    state.sse = null;
  }
  renderLeftRuns();
  const detail = await fetchJSON(`/api/runs/${encodeURIComponent(runId)}`);
  state.detail = detail;
  renderRunHeader();
  renderTraceList();
  renderInspector();

  if (detail.meta.status === "running") {
    const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/stream`);
    state.sse = es;
    es.onmessage = async (evt) => {
      try {
        const ev = JSON.parse(evt.data);
        if (!state.detail) return;
        const exists = state.detail.events.some((x) => x.seq === ev.seq);
        if (!exists) {
          state.detail.events.push(ev);
          if (ev.type === "run_end") {
            const refreshed = await fetchJSON(`/api/runs/${encodeURIComponent(runId)}`);
            state.detail = refreshed;
            await loadOverview();
          }
          renderRunHeader();
          renderTraceList();
          renderInspector();
        }
      } catch {}
    };
    es.addEventListener("end", () => {
      es.close();
      state.sse = null;
    });
  }
}

function renderRunHeader() {
  const hdr = $("run-header");
  const tb = $("trace-toolbar");
  const d = state.detail;
  if (!d) {
    tb.classList.add("hidden");
    return;
  }
  tb.classList.remove("hidden");
  const m = d.meta;
  const em = m.exact_match === true ? `<span class="badge b-ok">EM 匹配 ✓</span>`
    : m.exact_match === false ? `<span class="badge b-err">EM 不符 ✗</span>` : "";
  const cit = m.citation_ok ? `<span class="badge b-ok">引用可核验</span>` : `<span class="badge b-muted">引用待核</span>`;
  const gt = m.ground_truth ? `<span style="color:var(--text-muted);font-size:12px;">参考答案：<code>${esc(m.ground_truth)}</code></span>` : "";
  hdr.innerHTML = `
    <div class="rh-top">
      <p class="rh-q"><strong>${esc(m.question_id || "custom")}</strong> · ${esc(m.question)}</p>
      <span>${statusBadge(m.status)}</span>
    </div>
    <div class="rh-answer-bar">
      <span>最终答案：<strong>${esc(m.final_answer || "（运行中/暂无）")}</strong></span>
      ${em} ${cit} ${gt}
    </div>
    <div class="rh-stats">
      <span>耗时 ${fmtMs(m.elapsed_ms)}</span>
      <span>Tokens ${fmtTok(m.tokens?.total_tokens)} (in ${fmtTok(m.tokens?.input_tokens)} / out ${fmtTok(m.tokens?.output_tokens)})</span>
      <span>Lead ${m.lead_steps || 0} 步</span>
      <span>子代理 ${m.subagent_runs || 0} 次</span>
      <span>Dangling修复 ${m.dangling_repairs || 0}</span>
      <span>搜索报错 ${m.source_error_events || 0}</span>
      ${m.resumed_from_step ? `<span>续跑自 ${esc(m.resumed_from_step)}</span>` : ""}
    </div>
  `;
}

function matchFilter(ev) {
  const f = state.filter;
  if (f === "all") return true;
  if (f === "subagent") return ev.type.startsWith("subagent") || ev.agent.includes(":");
  if (f === "retrieval") return ["search_batch", "rerank", "fetch_compress", "fetch"].includes(ev.type);
  if (f === "guardrail") return ev.type.startsWith("middleware") || ev.status === "warn" || ev.status === "error";
  return true;
}

function renderTraceList() {
  const el = $("trace-list");
  const d = state.detail;
  if (!d) { el.innerHTML = ""; return; }
  const events = (d.events || []).filter(matchFilter);
  $("trace-count").textContent = `${events.length} 个事件`;
  if (!events.length) {
    el.innerHTML = `<div class="muted-empty" style="text-align:center;">当前筛选条件下暂无事件</div>`;
    return;
  }
  const maxOffset = Math.max(100, ...d.events.map((e) => (e.offset_ms || 0) + (e.elapsed_ms || 0)));

  el.innerHTML = events
    .map((ev) => {
      const dur = Math.max(0, ev.elapsed_ms || 0);
      const endOff = ev.offset_ms || 0;
      const startOff = Math.max(0, endOff - dur);
      const leftPct = Math.min(96, (startOff / maxOffset) * 100);
      const widthPct = Math.max(2, (dur / maxOffset) * 100);
      const barCls = ev.status === "error" ? "error"
        : ev.status === "warn" ? "warn"
        : ev.agent.startsWith("explorer") ? "explorer"
        : ev.agent.startsWith("verifier") ? "verifier"
        : "lead";
      const nested = ev.agent.includes(":") || ["rerank", "search_batch", "fetch_compress", "fetch", "skill_load"].includes(ev.type);
      const active = ev.seq === state.selectedSeq ? "active" : "";
      return `
        <div class="trace-row ${nested ? "nested" : ""} ${active}" data-seq="${ev.seq}">
          <div class="trace-title-cell">
            ${agentBadge(ev.agent)}
            <span class="trace-title" title="${esc(ev.title)}">${esc(ev.title)}</span>
          </div>
          <div class="wf-track">
            <div class="wf-bar ${barCls}" style="left:${leftPct.toFixed(1)}%;width:${widthPct.toFixed(1)}%"></div>
          </div>
          <div class="wf-ms">${fmtMs(ev.elapsed_ms)}</div>
        </div>
      `;
    })
    .join("");
  el.querySelectorAll(".trace-row").forEach((row) => {
    row.addEventListener("click", () => {
      state.selectedSeq = Number(row.dataset.seq);
      renderTraceList();
      renderInspector();
    });
  });
}

function renderInspector() {
  const d = state.detail;
  if (!d) {
    $("inspector-detail").innerHTML = `<div class="muted-empty">点击中间任意事件查看详情</div>`;
    $("inspector-rerank").innerHTML = "";
    $("inspector-citations").innerHTML = "";
    $("inspector-resume").innerHTML = "";
    return;
  }

  // 1. 详情
  const sel = d.events.find((e) => e.seq === state.selectedSeq) || d.events[d.events.length - 1];
  if (sel) {
    $("inspector-detail").innerHTML = `
      <div class="sec-title">选中事件</div>
      <div class="card">
        <div class="kv-grid">
          <div class="kv-k">类型</div><div class="kv-v">${esc(sel.type)}</div>
          <div class="kv-k">Agent</div><div class="kv-v">${esc(sel.agent)}</div>
          <div class="kv-k">状态</div><div>${statusBadge(sel.status)}</div>
          <div class="kv-k">耗时</div><div class="kv-v">${fmtMs(sel.elapsed_ms)}</div>
          <div class="kv-k">时间</div><div class="kv-v">${esc(sel.ts)}</div>
        </div>
      </div>
      <div class="sec-title">结构化载荷</div>
      <pre class="json-box">${esc(JSON.stringify(sel.data, null, 2))}</pre>
    `;
  }

  // 2. 重排与 source_errors
  const rerankEvents = d.events.filter((e) => e.type === "rerank");
  const errEvents = d.events.filter((e) => e.type === "search_batch" && e.data?.source_errors && Object.keys(e.data.source_errors).length);
  let rrHtml = "";
  if (errEvents.length) {
    rrHtml += `<div class="sec-title">显式搜索源报错（绝不静默吞没）</div>`;
    rrHtml += errEvents.map((e) => `
      <div class="card" style="border-color:#fde68a;background:var(--warn-bg);">
        <div style="font-weight:500;font-size:12px;margin-bottom:4px;">${esc(e.data.query)} · ${esc(e.data.empty_reason)}</div>
        <pre class="json-box">${esc(JSON.stringify(e.data.source_errors, null, 2))}</pre>
      </div>
    `).join("");
  }
  if (rerankEvents.length) {
    rrHtml += `<div class="sec-title">抓取前 snippet 重排漏斗</div>`;
    rrHtml += rerankEvents.map((ev) => `
      <div class="card">
        <div style="font-weight:600;font-size:12px;margin-bottom:6px;">${esc(ev.data.query)}</div>
        ${(ev.data.ranked || []).map((r) => `
          <div class="rank-item">
            <div class="rank-top">
              <a class="rank-title" href="${esc(r.url)}" target="_blank" rel="noreferrer">${esc(r.title)}</a>
              <span class="badge ${r.kept ? "b-ok" : "b-muted"}">${r.score}/10 · ${r.kept ? "抓取" : "过滤"}</span>
            </div>
            <div class="rank-bar-bg"><div class="rank-bar-fill ${r.kept ? "" : "drop"}" style="width:${(r.score * 10).toFixed(0)}%"></div></div>
            <div class="rank-reason">[${esc(r.source)}] ${esc(r.reason)}</div>
          </div>
        `).join("")}
      </div>
    `).join("");
  }
  $("inspector-rerank").innerHTML = rrHtml || `<div class="muted-empty">本次运行暂无重排记录或搜索源报错。</div>`;

  // 3. 引用凭证
  const cits = d.citations || [];
  $("inspector-citations").innerHTML = cits.length
    ? `<div class="sec-title">可核验引用（${cits.length} 条）</div>` + cits.map((c) => `
        <div class="cit-card">
          <div class="cit-head">
            <strong>[${esc(c.id)}] ${esc(c.title || "来源")}</strong>
            <span class="badge ${c.verified ? "b-ok" : "b-muted"}">${c.verified ? "verifier 已核验" : "待核/辅助"}</span>
          </div>
          <div class="cit-quote">${esc(c.quote)}</div>
          <a class="cit-link" href="${esc(c.url)}" target="_blank" rel="noreferrer">${esc(c.url)}</a>
        </div>
      `).join("")
    : `<div class="muted-empty">暂未登记引用凭证。</div>`;

  // 4. 断点续跑 & 子代理隔间 & uploads 三抽屉
  const cps = d.checkpoints || [];
  const subs = d.subagents || {};
  let resHtml = `<div class="sec-title">uploads 只读抽屉</div><div class="card">${(d.uploads || []).map((f) => `<span class="chip">${esc(f)}</span>`).join(" ") || "空"}</div>`;
  resHtml += `<div class="sec-title">JSON 分层断点（新开运行续跑，不覆盖原存档）</div><div class="card">`;
  resHtml += cps.length
    ? cps.map((cp) => `
        <div class="cp-row">
          <code style="font-size:11.5px;">${esc(cp)}</code>
          <button class="btn btn-ghost btn-resume" data-step="${esc(cp)}">从此续跑</button>
        </div>
      `).join("")
    : `<div class="muted-empty">暂无断点文件</div>`;
  resHtml += `</div>`;
  const subKeys = Object.keys(subs);
  if (subKeys.length) {
    resHtml += `<div class="sec-title">子代理独立隔间快照（workspace/subagents）</div>`;
    resHtml += subKeys.map((k) => `
      <div class="card">
        <div style="display:flex;justify-content:space-between;margin-bottom:6px;">
          <strong style="font-size:12px;">${esc(k)}</strong>
          <span class="badge b-muted">${esc(subs[k]?.result?.context_mode || "isolated")}</span>
        </div>
        <pre class="json-box">${esc(JSON.stringify(subs[k]?.result, null, 2))}</pre>
      </div>
    `).join("");
  }
  $("inspector-resume").innerHTML = resHtml;
  $("inspector-resume").querySelectorAll(".btn-resume").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const prevTop = state.overview?.runs?.[0]?.run_id || "";
        await fetchJSON("/api/resume", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ parent_run_id: d.meta.run_id, checkpoint_step: btn.dataset.step }),
        });
        await pollUntilStarted(prevTop);
      } catch (err) {
        alert(err.message);
      }
    });
  });
}

async function pollUntilStarted(prevTopId = "") {
  for (let i = 0; i < 8; i++) {
    await loadOverview();
    const first = state.overview?.runs?.[0];
    if (first && first.run_id !== prevTopId) {
      await selectRun(first.run_id);
      return;
    }
    await new Promise((r) => setTimeout(r, 250));
  }
}

function wireEvents() {
  document.querySelectorAll("[data-left-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.leftTab = btn.dataset.leftTab;
      document.querySelectorAll("[data-left-tab]").forEach((b) => b.classList.toggle("active", b === btn));
      $("left-runs-view").classList.toggle("hidden", state.leftTab !== "runs");
      $("left-matrix-view").classList.toggle("hidden", state.leftTab !== "matrix");
    });
  });
  document.querySelectorAll("[data-right-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.rightTab = btn.dataset.rightTab;
      document.querySelectorAll("[data-right-tab]").forEach((b) => b.classList.toggle("active", b === btn));
      ["detail", "rerank", "citations", "resume"].forEach((k) => {
        $(`inspector-${k}`).classList.toggle("hidden", state.rightTab !== k);
      });
    });
  });
  document.querySelectorAll(".pill-filter").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.filter = btn.dataset.filter;
      document.querySelectorAll(".pill-filter").forEach((b) => b.classList.toggle("active", b === btn));
      renderTraceList();
    });
  });
  $("btn-run").addEventListener("click", async () => {
    try {
      const prevTop = state.overview?.runs?.[0]?.run_id || "";
      const qid = $("qid-select").value || "Q4";
      const repeat = Math.max(1, Math.min(20, Number($("repeat-input").value || 1)));
      await fetchJSON("/api/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question_id: qid, repeat }),
      });
      await pollUntilStarted(prevTop);
    } catch (err) { alert(err.message); }
  });
  $("btn-eval").addEventListener("click", async () => {
    try {
      const prevTop = state.overview?.runs?.[0]?.run_id || "";
      await fetchJSON("/api/eval", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ limit: 11 }),
      });
      await pollUntilStarted(prevTop);
    } catch (err) { alert(err.message); }
  });
  $("btn-stop").addEventListener("click", async () => {
    await fetchJSON("/api/stop", { method: "POST" });
    await loadOverview();
  });
}

(async function init() {
  wireEvents();
  await loadOverview();
  const first = state.overview?.runs?.[0];
  if (first) await selectRun(first.run_id);
  setInterval(loadOverview, 4000);
})();
