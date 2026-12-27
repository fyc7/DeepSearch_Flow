// DeepSearch_Flow v0.2.0 · 极简三栏 Trace 工作台（默认关键主线 + 点击向下展开子代理细节）
const state = {
  overview: null,
  selectedRunId: "",
  detail: null,
  selectedSeq: null,
  filter: "key", // key | all | guardrail
  expandedGroups: new Set(),
  leftTab: "runs",
  rightTab: "detail",
  sse: null,
  expandedDatasets: new Set(),
  expandedVersions: new Set(),
  expandedFamilies: new Set(),
  knownDatasets: new Set(),
  versionsInitialized: false,
  lastLatestVersion: "",
  lineage: null,
  lineageSelectedVer: "",
  lineageExpandedFamilies: new Set(),
  lineageInitFamilies: false,
  lineageOnlyWithRuns: false,
  showLineage: false,
  pinReviewOk: false,
  pinReviewNo: false,
  pinReviewMid: false,
  reviewHeight: Math.max(64, Math.min(520, Number(localStorage.getItem("dsf_review_h") || 132))),
  reviewScrollOk: 0,
  reviewScrollNo: 0,
  reviewScrollMid: 0,
};

const $ = (id) => document.getElementById(id);

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function clip(s, n) {
  const txt = String(s ?? "").replace(/\s+/g, " ").trim();
  return txt.length > n ? `${txt.slice(0, n)}…` : txt;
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
    interrupted: ["b-warn", "已中断"],
    budget_exhausted: ["b-warn", "预算熔断"],
    failed: ["b-err", "异常"],
    ok: ["b-ok", "OK"],
    warn: ["b-warn", "注意"],
    error: ["b-err", "错误"],
    empty: ["b-muted", "0条"],
    muted: ["b-muted", "存档"],
    timed_out: ["b-warn", "超时隔离"],
    no_evidence: ["b-muted", "无证据"],
    budget_blocked: ["b-warn", "熔断"],
    supported: ["b-ok", "已证实"],
    rejected: ["b-err", "已否决"],
    insufficient: ["b-muted", "缺证据"],
    verified: ["b-ok", "已核实"],
    discarded: ["b-err", "确凿证伪"],
    pending: ["b-warn", "待重验"],
    deferred: ["b-muted", "暂放待唤"],
    stale: ["b-muted", "搁置"],
  };
  const [cls, label] = map[status] || ["b-muted", status || "—"];
  return `<span class="badge ${cls}">${esc(label)}</span>`;
}

function agentBadge(agent) {
  if (!agent) return "";
  if (agent.startsWith("explorer")) return `<span class="badge b-exp">EXP</span>`;
  if (agent.startsWith("verifier")) return `<span class="badge b-ver">VER</span>`;
  if (agent.startsWith("hyp:")) return `<span class="badge b-ok">HYP</span>`;
  if (agent === "mentor") return `<span class="badge b-men">MEN</span>`;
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

  if (!state._limitsInitialized && data.guardrails) {
    $("max-steps-input").value = data.guardrails.max_total_steps || 18;
    $("max-tools-input").value = data.guardrails.max_total_tool_calls || 45;
    state._limitsInitialized = true;
  }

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

function parseVersionKey(ver) {
  const m = String(ver || "").trim().match(/^v?(\d+)\.(\d+)\.(\d+)$/);
  if (!m) return [-1, -1, -1, String(ver || "")];
  return [Number(m[1]), Number(m[2]), Number(m[3]), String(ver || "")];
}

function versionFamily(ver) {
  const m = String(ver || "").trim().match(/^v?(\d+)\.(\d+)(?:\.\d+)?$/);
  if (m) return `v${m[1]}.${m[2]}`;
  return String(ver || "").trim() || "untagged";
}

function parseFamilyKey(fam) {
  const m = String(fam || "").trim().match(/^v?(\d+)\.(\d+)$/);
  if (!m) return [-1, -1, String(fam || "")];
  return [Number(m[1]), Number(m[2]), String(fam || "")];
}

function cmpVersionDesc(a, b) {
  const ka = parseVersionKey(a);
  const kb = parseVersionKey(b);
  for (let i = 0; i < 3; i++) {
    if (kb[i] !== ka[i]) return kb[i] - ka[i];
  }
  return kb[3].localeCompare(ka[3]);
}

function cmpFamilyDesc(a, b) {
  const ka = parseFamilyKey(a);
  const kb = parseFamilyKey(b);
  for (let i = 0; i < 2; i++) {
    if (kb[i] !== ka[i]) return kb[i] - ka[i];
  }
  return kb[2].localeCompare(ka[2]);
}

function renderRunCardHtml(r) {
  const dsKey = runDatasetKey(r);
  const em = r.exact_match === true ? `<span class="badge b-ok">EM ✓</span>`
    : r.semantic_match === true ? `<span class="badge b-ok">语义 ✓</span>`
    : r.exact_match === false ? `<span class="badge b-err">EM ✗</span>`
    : (dsKey !== "validation" && r.status !== "running") ? `<span class="badge b-muted">盲测</span>` : "";
  const chain = r.chain_complete === true ? `<span class="badge b-ok">链完整</span>`
    : r.chain_complete === false ? `<span class="badge b-warn">断链</span>` : "";
  const resumeTag = r.parent_run_id ? `<span class="badge b-muted">续跑</span>` : "";
  const active = r.run_id === state.selectedRunId ? "active" : "";
  return `
    <div class="run-card ${active}" data-run-id="${esc(r.run_id)}">
      <div class="run-card-top">
        <span class="run-card-id">${esc(r.question_id || "custom")} ${resumeTag}</span>
        <span>${em} ${chain} ${statusBadge(r.status)}</span>
      </div>
      <div class="run-card-q">${esc(r.question)}</div>
      <div class="run-card-meta">
        <span>${fmtMs(r.elapsed_ms)}</span>
        <span>${fmtTok(r.tokens?.total_tokens)} tok</span>
        <span>${r.subagent_runs || 0} sub</span>
        ${r.hypothesis_checks ? `<span>${r.hypothesis_checks} hyp</span>` : ""}
        ${r.source_error_events ? `<span style="color:var(--warn)">⚠${r.source_error_events}</span>` : ""}
      </div>
    </div>
  `;
}

function runQuestionSortKey(qid) {
  const raw = String(qid || "").trim();
  const m = raw.match(/^([A-Z]+)(\d+)$/i);
  if (m) return [m[1].toUpperCase() === "Q" ? 0 : 1, parseInt(m[2], 10), m[1].toUpperCase()];
  if (raw) return [2, 0, raw.toLowerCase()];
  return [3, 0, ""];
}

function cmpRunByQidThenTime(a, b) {
  const ka = runQuestionSortKey(a.question_id);
  const kb = runQuestionSortKey(b.question_id);
  if (ka[0] !== kb[0]) return ka[0] - kb[0];
  if (ka[1] !== kb[1]) return ka[1] - kb[1];
  if (ka[2] !== kb[2]) return ka[2].localeCompare(kb[2]);
  const ta = String(a.created_at || a.run_id || "");
  const tb = String(b.created_at || b.run_id || "");
  return tb.localeCompare(ta);
}

function runDatasetKey(r) {
  const exp = String(r?.extra?.dataset || "").trim();
  if (exp) return exp;
  if (/^B\d+$/i.test(String(r?.question_id || "").trim())) return "blind_10_20261227";
  return "validation";
}

function datasetDisplayName(ds) {
  if (ds === "validation") return "验证集 · Q1–Q11";
  if (/^gaia/i.test(ds)) return `GAIA 验证集 · ${ds}`;
  return `盲测抽样 · ${ds}`;
}

function renderLeftRuns() {
  const el = $("left-runs-view");
  const runs = state.overview?.runs || [];
  if (!runs.length) {
    el.innerHTML = `<div class="inspector-body muted-empty">暂无运行记录。点右上角“运行 / 重跑”即可开始。</div>`;
    return;
  }

  // 三级分层：数据集文件夹 → v0.x 主系列 → v0.x.y 小版本（组内按自然题号 Q1/Q2 或 B1/B2 排序，同题按时间倒序）
  const dsMap = new Map();
  const dsLatestTs = new Map();
  for (const r of runs) {
    const ds = runDatasetKey(r);
    const ver = (r.app_version || "").trim() || "untagged";
    const fam = versionFamily(ver);
    if (!dsMap.has(ds)) dsMap.set(ds, new Map());
    const famMap = dsMap.get(ds);
    if (!famMap.has(fam)) famMap.set(fam, new Map());
    const verMap = famMap.get(fam);
    if (!verMap.has(ver)) verMap.set(ver, []);
    verMap.get(ver).push(r);
    const ts = String(r.created_at || r.run_id || "");
    if (!dsLatestTs.has(ds) || ts > dsLatestTs.get(ds)) dsLatestTs.set(ds, ts);
  }
  const datasets = [...dsMap.keys()].sort((a, b) => (dsLatestTs.get(b) || "").localeCompare(dsLatestTs.get(a) || ""));
  const newestDs = datasets[0] || "";
  const newestFamMap = newestDs ? dsMap.get(newestDs) : null;
  const newestFam = newestFamMap ? [...newestFamMap.keys()].sort(cmpFamilyDesc)[0] || "" : "";
  const newestVer = newestFam ? [...newestFamMap.get(newestFam).keys()].sort(cmpVersionDesc)[0] || "" : "";

  if (!state.versionsInitialized && newestDs) {
    state.expandedDatasets = new Set([newestDs]);
    state.expandedFamilies = new Set(newestFam ? [`${newestDs}::${newestFam}`] : []);
    state.expandedVersions = new Set(newestVer ? [`${newestDs}::${newestVer}`] : []);
    state.knownDatasets = new Set(datasets);
    state.lastLatestVersion = newestVer;
    state.versionsInitialized = true;
  } else {
    // 发现新建数据集文件夹（如刚启动盲测抽样）时自动展开一次，保留其余手动折叠状态
    for (const ds of datasets) {
      if (!state.knownDatasets.has(ds)) {
        state.knownDatasets.add(ds);
        const fm = dsMap.get(ds);
        const topF = [...fm.keys()].sort(cmpFamilyDesc)[0] || "";
        const topV = topF ? [...fm.get(topF).keys()].sort(cmpVersionDesc)[0] || "" : "";
        state.expandedDatasets.add(ds);
        if (topF) state.expandedFamilies.add(`${ds}::${topF}`);
        if (topV) state.expandedVersions.add(`${ds}::${topV}`);
      }
    }
    if (newestVer && state.lastLatestVersion && newestVer !== state.lastLatestVersion && cmpVersionDesc(newestVer, state.lastLatestVersion) < 0) {
      state.expandedDatasets.add(newestDs);
      state.expandedFamilies.add(`${newestDs}::${newestFam}`);
      state.expandedVersions.add(`${newestDs}::${newestVer}`);
      state.lastLatestVersion = newestVer;
    }
  }

  el.innerHTML = datasets
    .map((ds) => {
      const famMap = dsMap.get(ds);
      const families = [...famMap.keys()].sort(cmpFamilyDesc);
      const latestFam = families[0] || "";
      const latestVer = latestFam ? [...famMap.get(latestFam).keys()].sort(cmpVersionDesc)[0] || "" : "";
      const dsItems = families.flatMap((f) => [...famMap.get(f).values()].flat());
      const dsOpen = state.expandedDatasets.has(ds);
      const dsRunning = dsItems.some((r) => r.status === "running");
      const dsOk = dsItems.filter((r) => r.exact_match === true || r.semantic_match === true).length;
      const dsBud = dsItems.filter((r) => r.status === "budget_exhausted").length;
      const dsStats = [`${dsItems.length}次`];
      if (dsOk) dsStats.push(`✓${dsOk}`);
      if (dsBud) dsStats.push(`熔${dsBud}`);

      const famHtml = dsOpen
        ? `<div class="ds-body">${families
            .map((fam) => {
              const famKey = `${ds}::${fam}`;
              const verMap = famMap.get(fam);
              const vers = [...verMap.keys()].sort(cmpVersionDesc);
              const allItems = vers.flatMap((v) => verMap.get(v) || []);
              const famOpen = state.expandedFamilies.has(famKey);
              const isLatestFam = fam === latestFam;
              const famRunning = allItems.some((r) => r.status === "running");
              const famOk = allItems.filter((r) => r.exact_match === true || r.semantic_match === true).length;
              const famBud = allItems.filter((r) => r.status === "budget_exhausted").length;
              const famStats = [`${vers.length}版`, `${allItems.length}次`];
              if (famOk) famStats.push(`✓${famOk}`);
              if (famBud) famStats.push(`熔${famBud}`);

              const innerHtml = famOpen
                ? `<div class="fam-body">${vers
                    .map((ver) => {
                      const verKey = `${ds}::${ver}`;
                      const items = [...(verMap.get(ver) || [])].sort(cmpRunByQidThenTime);
                      const verOpen = state.expandedVersions.has(verKey);
                      const isLatestVer = ver === latestVer;
                      const verRunning = items.some((r) => r.status === "running");
                      const okCnt = items.filter((r) => r.exact_match === true || r.semantic_match === true).length;
                      const budCnt = items.filter((r) => r.status === "budget_exhausted").length;
                      const statParts = [`${items.length}次`];
                      if (okCnt) statParts.push(`✓${okCnt}`);
                      if (budCnt) statParts.push(`熔${budCnt}`);
                      const cardsHtml = verOpen ? `<div class="ver-body">${items.map(renderRunCardHtml).join("")}</div>` : "";
                      return `
                        <div class="ver-group sub ${verOpen ? "open" : ""}" data-ver="${esc(verKey)}">
                          <button type="button" class="ver-header sub ${verOpen ? "open" : ""}" data-ver-toggle="${esc(verKey)}" aria-expanded="${verOpen}">
                            <span class="ver-left">
                              <span class="ver-caret">${verOpen ? "▾" : "▸"}</span>
                              <span class="ver-title">${esc(ver)}</span>
                              ${isLatestVer ? `<span class="badge b-run">最新</span>` : ""}
                              ${verRunning ? `<span class="ver-live-dot" title="运行中"></span>` : ""}
                            </span>
                            <span class="ver-stats">${esc(statParts.join(" · "))}</span>
                          </button>
                          ${cardsHtml}
                        </div>
                      `;
                    })
                    .join("")}</div>`
                : "";

              return `
                <div class="fam-group ${famOpen ? "open" : ""}" data-fam="${esc(famKey)}">
                  <button type="button" class="fam-header ${famOpen ? "open" : ""}" data-fam-toggle="${esc(famKey)}" aria-expanded="${famOpen}">
                    <span class="ver-left">
                      <span class="ver-caret">${famOpen ? "▾" : "▸"}</span>
                      <span class="fam-title">${esc(fam)}</span>
                      ${isLatestFam ? `<span class="badge b-run">最新</span>` : ""}
                      ${famRunning ? `<span class="ver-live-dot" title="运行中"></span>` : ""}
                    </span>
                    <span class="ver-stats">${esc(famStats.join(" · "))}</span>
                  </button>
                  ${innerHtml}
                </div>
              `;
            })
            .join("")}</div>`
        : "";

      return `
        <div class="ds-group ${dsOpen ? "open" : ""}" data-ds="${esc(ds)}">
          <button type="button" class="ds-header ${dsOpen ? "open" : ""}" data-ds-toggle="${esc(ds)}" aria-expanded="${dsOpen}">
            <span class="ver-left">
              <span class="ver-caret">${dsOpen ? "▾" : "▸"}</span>
              <span class="ds-title">${esc(datasetDisplayName(ds))}</span>
              ${dsRunning ? `<span class="ver-live-dot" title="运行中"></span>` : ""}
            </span>
            <span class="ver-stats">${esc(dsStats.join(" · "))}</span>
          </button>
          ${famHtml}
        </div>
      `;
    })
    .join("");

  el.querySelectorAll("[data-ds-toggle]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ds = btn.dataset.dsToggle;
      if (state.expandedDatasets.has(ds)) state.expandedDatasets.delete(ds);
      else state.expandedDatasets.add(ds);
      renderLeftRuns();
    });
  });
  el.querySelectorAll("[data-fam-toggle]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const f = btn.dataset.famToggle;
      if (state.expandedFamilies.has(f)) state.expandedFamilies.delete(f);
      else state.expandedFamilies.add(f);
      renderLeftRuns();
    });
  });
  el.querySelectorAll("[data-ver-toggle]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const v = btn.dataset.verToggle;
      if (state.expandedVersions.has(v)) state.expandedVersions.delete(v);
      else state.expandedVersions.add(v);
      renderLeftRuns();
    });
  });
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
      旧基线对照（DeepSearch_Agent/runs 只读）：检测到 <strong>${baseRuns}</strong> 条历史记录元数据。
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
  state.expandedGroups.clear();
  if (state.sse) {
    state.sse.close();
    state.sse = null;
  }
  const hit = (state.overview?.runs || []).find((r) => r.run_id === runId);
  if (hit && hit.app_version) {
    const ds = runDatasetKey(hit);
    state.expandedDatasets.add(ds);
    state.expandedFamilies.add(`${ds}::${versionFamily(hit.app_version)}`);
    state.expandedVersions.add(`${ds}::${hit.app_version}`);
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
  // 运行中若 meta.json 尚未落盘最终字段，从最新 progress_snapshot SSE 事件实时读取！
  const liveSnap = [...(d.events || [])].reverse().find((e) => e.type === "progress_snapshot")?.data || null;
  const activeChecklist = (m.constraint_checklist || []).length
    ? m.constraint_checklist
    : (liveSnap?.constraint_checklist || []);
  const activeHyps = (m.hypotheses || []).length
    ? m.hypotheses
    : (liveSnap?.hypotheses || []);
  const activeRejected = (m.rejected_clues || []).length
    ? m.rejected_clues
    : (liveSnap?.rejected_clues || []);
  const activeRevisions = (m.revision_log || []).length
    ? m.revision_log
    : (liveSnap?.revision_log || []);
  const liveTokens = m.tokens?.total_tokens || liveSnap?.tokens?.total_tokens || 0;
  const liveLeadSteps = m.lead_steps || liveSnap?.lead_steps || 0;
  const liveSubRuns = m.subagent_runs || liveSnap?.subagent_runs || 0;
  const liveHypChecks = m.hypothesis_checks || liveSnap?.hypothesis_checks || 0;
  const liveSrcErrs = m.source_error_events || liveSnap?.source_error_events || 0;
  const liveElapsed = m.elapsed_ms || liveSnap?.elapsed_ms || 0;

  const em = m.exact_match === true ? `<span class="badge b-ok">EM 匹配 ✓</span>`
    : m.semantic_match === true ? `<span class="badge b-ok" title="归一化或语义等效匹配（严格 EM 未中）">语义匹配 ✓</span>`
    : m.exact_match === false ? `<span class="badge b-err">EM 不符 ✗</span>` : "";
  const chain = m.chain_complete === true
    ? `<span class="badge b-ok">证据链闭环 ✓</span>`
    : m.chain_complete === false
    ? `<span class="badge b-warn">证据链存在断链 ⚠</span>`
    : "";
  const cit = m.citation_ok ? `<span class="badge b-ok">引用可核验</span>` : `<span class="badge b-muted">引用待核</span>`;
  const gt = m.ground_truth ? `<span style="color:var(--text-muted);font-size:12px;">参考答案：<code>${esc(m.ground_truth)}</code></span>` : "";

  const checklistHtml = activeChecklist.length
    ? `<div class="checklist-strip">${activeChecklist.map((c) => {
        const ok = c.status === "verified";
        const cls = ok ? "ok" : (m.status === "running" ? "" : "no");
        const icon = ok ? "✓" : (m.status === "running" ? "·" : "✗");
        const cid = c.citation_id ? ` [${esc(c.citation_id)}]` : "";
        return `<span class="chk-pill ${cls}" title="${esc(c.evidence)}">${icon} ${esc(clip(c.constraint || "", 26))}${cid}</span>`;
      }).join("")}</div>`
    : "";

  const hypHtml = activeHyps.length
    ? `<div class="checklist-strip">${activeHyps.map((h) => {
        const cls = h.status === "verified" ? "ok" : h.status === "discarded" ? "no" : "";
        const icon = h.status === "verified" ? "✓" : h.status === "discarded" ? "✗" : h.status === "stale" ? "⏸" : h.status === "deferred" ? "◷" : (h.retry_priority ? "↻" : "·");
        const att = h.attempts ? ` ${h.attempts}/${h.max_attempts || 3}` : "";
        const cid = (h.citation_ids || []).length && h.status === "verified" ? ` [${esc(h.citation_ids[0])}]` : "";
        const scoreVal = Math.pow(
          Math.max(1, Number(h.confidence || 3)) * Math.max(1, Number(h.scope_reduction || 3)) * Math.max(1, Number(h.verifiability || 3)),
          1 / 3
        ).toFixed(1);
        const tip = [
          `标尺 ★${scoreVal}（把握${h.confidence || 3}/消元${h.scope_reduction || 3}/可验${h.verifiability || 3}）${h.score_reason ? `：${h.score_reason}` : ""}`,
          h.evidence || h.claim,
          (h.rewrite_queries || []).length ? `改写建议: ${h.rewrite_queries.join(" / ")}` : "",
        ].filter(Boolean).join(" | ");
        return `<span class="chk-pill ${cls}" title="${esc(tip)}">${esc(h.id)} ${icon}${att} ${esc(clip(h.claim || "", 22))}${cid}</span>`;
      }).join("")}</div>`
    : "";

  const revChanges = activeRevisions.filter((r) => r.op && r.op !== "propose");
  const mergedIds = new Set(revChanges.filter((r) => r.op === "merge").map((r) => r.kept_id || (r.target_ids || [])[0]).filter(Boolean));
  const replacedIds = new Set(revChanges.filter((r) => r.op === "replace").map((r) => r.target_id).filter(Boolean));

  const confirmedItems = [
    ...activeChecklist.filter((c) => c.status === "verified").map((c) => ({
      tag: "约束",
      text: c.constraint || c.evidence || "",
      note: c.evidence && c.evidence !== c.constraint ? c.evidence : "",
      cids: c.citation_id ? [c.citation_id] : [],
    })),
    ...activeHyps.filter((h) => h.status === "verified").map((h) => {
      const marks = [];
      if (mergedIds.has(h.id)) marks.push("已合并");
      else if (replacedIds.has(h.id) || String(h.evidence || "").startsWith("[老师凭新证替换]")) marks.push("已修正");
      return {
        tag: marks.length ? `${h.id}·${marks[0]}` : h.id,
        text: h.claim || "",
        note: h.evidence || "",
        cids: h.citation_ids || [],
      };
    }),
  ];

  const rejectedItems = [
    ...activeRejected.map((r) => ({
      tag: r.source || "排除",
      text: r.pattern || r.claim || "",
      note: r.reason || "",
      cids: r.citation_ids || [],
    })),
    ...activeHyps
      .filter((h) => h.status === "discarded" && !activeRejected.some((r) => r.source === h.id))
      .map((h) => ({
        tag: h.id,
        text: h.claim || "",
        note: h.evidence || "",
        cids: h.citation_ids || [],
      })),
  ];

  const pendingItems = [
    ...activeHyps
      .filter((h) => ["pending", "deferred", "stale"].includes(h.status))
      .map((h) => {
        const demoted = Number(h.demote_count || 0) > 0;
        const stLbl = h.status === "deferred" ? "暂放"
          : h.status === "stale" ? (demoted ? "下架搁置" : "搁置")
          : demoted ? "标疑下架"
          : (h.retry_priority ? "优先重验" : "待验");
        const att = h.attempts ? ` ${h.attempts}/${h.max_attempts || 3}` : "";
        return {
          tag: `${h.id} ${stLbl}${att}`,
          text: h.claim || "",
          note: [h.evidence || "", (h.rewrite_queries || []).length ? `改写建议: ${h.rewrite_queries.join(" / ")}` : ""].filter(Boolean).join(" | "),
          cids: h.citation_ids || [],
        };
      }),
    ...activeChecklist
      .filter((c) => c.status !== "verified")
      .map((c) => ({
        tag: "约束待核",
        text: c.constraint || "",
        note: c.evidence || "核验中 / 待闭环",
        cids: [],
      })),
  ];

  const reviewHtml = (confirmedItems.length || rejectedItems.length || pendingItems.length)
    ? `<div class="review-grid">
        <div class="review-box ok" id="review-box-ok" style="height:${state.reviewHeight}px;">
          <div class="review-head">
            <span>✓ 已查过 · 可以确认（${confirmedItems.length}）</span>
            <button type="button" class="pin-btn ${state.pinReviewOk ? "active" : ""}" id="btn-pin-ok" title="开启后始终自动滚动到最末行">${state.pinReviewOk ? "↓ 跟随中" : "↓ 跟随末行"}</button>
          </div>
          ${confirmedItems.length
            ? confirmedItems.map((it) => `
                <div class="review-item" title="${esc(it.note || it.text)}">
                  <span class="badge b-ok">${esc(it.tag)}</span>
                  <span class="review-text">${esc(it.text)}${it.cids.length ? ` <code>[${esc(it.cids.join(","))}]</code>` : ""}</span>
                </div>`).join("")
            : `<div class="review-empty">暂无已确认项</div>`}
        </div>
        <div class="review-box no" id="review-box-no" style="height:${state.reviewHeight}px;">
          <div class="review-head">
            <span>✗ 已查过 · 不符合（${rejectedItems.length}）</span>
            <button type="button" class="pin-btn ${state.pinReviewNo ? "active" : ""}" id="btn-pin-no" title="开启后始终自动滚动到最末行">${state.pinReviewNo ? "↓ 跟随中" : "↓ 跟随末行"}</button>
          </div>
          ${rejectedItems.length
            ? rejectedItems.map((it) => `
                <div class="review-item" title="${esc(it.note || it.text)}">
                  <span class="badge b-err">${esc(it.tag)}</span>
                  <span class="review-text">${esc(it.text)}${it.cids.length ? ` <code>[${esc(it.cids.join(","))}]</code>` : ""}</span>
                </div>`).join("")
            : `<div class="review-empty">暂无确凿不符合项</div>`}
        </div>
        <div class="review-box mid" id="review-box-mid" style="height:${state.reviewHeight}px;">
          <div class="review-head">
            <span>◷ 待验 / 暂放 / 搁置（${pendingItems.length}）</span>
            <button type="button" class="pin-btn ${state.pinReviewMid ? "active" : ""}" id="btn-pin-mid" title="开启后始终自动滚动到最末行">${state.pinReviewMid ? "↓ 跟随中" : "↓ 跟随末行"}</button>
          </div>
          ${pendingItems.length
            ? pendingItems.map((it) => `
                <div class="review-item" title="${esc(it.note || it.text)}">
                  <span class="badge b-warn">${esc(it.tag)}</span>
                  <span class="review-text">${esc(it.text)}${it.cids.length ? ` <code>[${esc(it.cids.join(","))}]</code>` : ""}</span>
                </div>`).join("")
            : `<div class="review-empty">暂无待验/未决项</div>`}
        </div>
      </div>
      <div class="review-resizer" id="review-resizer" title="按住上下拖动调整汇总区高度"></div>`
    : "";

  const prevOk = $("review-box-ok");
  const prevNo = $("review-box-no");
  const prevMid = $("review-box-mid");
  if (prevOk) state.reviewScrollOk = prevOk.scrollTop;
  if (prevNo) state.reviewScrollNo = prevNo.scrollTop;
  if (prevMid) state.reviewScrollMid = prevMid.scrollTop;

  const opLabels = { merge: "合并", demote: "下架", replace: "修正", rehabilitate: "平反", recheck: "复核" };
  const revCounts = {};
  for (const r of revChanges) revCounts[r.op] = (revCounts[r.op] || 0) + 1;
  const revCountTxt = Object.entries(revCounts).map(([k, v]) => `${opLabels[k] || k}${v}`).join(" · ");
  const revHtml = revChanges.length
    ? `<div class="rev-strip" title="外侧老师对已有证据账本的实际修订（不含新增待验猜测）">
        <strong>账本改动（${revChanges.length}：${esc(revCountTxt)}）</strong>：${revChanges.slice(-6).map((r) => {
          const opName = opLabels[r.op] || r.op;
          const target = r.target_id || (r.target_ids || []).join("+") || r.pattern || "";
          return `[${esc(opName)} ${esc(target)}${(r.citation_ids || []).length ? ` (${esc(r.citation_ids.join(","))})` : ""}]`;
        }).join(" · ")}
      </div>`
    : "";

  hdr.innerHTML = `
    <div class="rh-top">
      <p class="rh-q"><strong>${esc(m.question_id || "custom")}</strong> · ${esc(m.question)}</p>
      <span>${statusBadge(m.status)}</span>
    </div>
    <div class="rh-answer-bar">
      <span>最终答案：<strong>${esc(m.final_answer || "（运行中/暂无）")}</strong></span>
      ${em} ${chain} ${cit} ${gt}
    </div>
    ${checklistHtml}
    ${hypHtml}
    ${reviewHtml}
    ${revHtml}
    <div class="rh-stats">
      <span>耗时 ${fmtMs(liveElapsed)}</span>
      <span>Tokens ${fmtTok(liveTokens)}</span>
      <span>Lead ${liveLeadSteps} 轮</span>
      <span>子代理 ${liveSubRuns} 次</span>
      <span>猜测核验 ${liveHypChecks} 次（不计子代理上限）</span>
      <span>搜索报错 ${liveSrcErrs}</span>
      ${m.resumed_from_step ? `<span>续跑自 ${esc(m.resumed_from_step)}</span>` : ""}
    </div>
  `;

  const boxOk = $("review-box-ok");
  const boxNo = $("review-box-no");
  const boxMid = $("review-box-mid");
  if (boxOk) boxOk.scrollTop = state.pinReviewOk ? boxOk.scrollHeight : state.reviewScrollOk;
  if (boxNo) boxNo.scrollTop = state.pinReviewNo ? boxNo.scrollHeight : state.reviewScrollNo;
  if (boxMid) boxMid.scrollTop = state.pinReviewMid ? boxMid.scrollHeight : state.reviewScrollMid;

  const pinOkBtn = $("btn-pin-ok");
  if (pinOkBtn) {
    pinOkBtn.addEventListener("click", () => {
      state.pinReviewOk = !state.pinReviewOk;
      pinOkBtn.classList.toggle("active", state.pinReviewOk);
      pinOkBtn.textContent = state.pinReviewOk ? "↓ 跟随中" : "↓ 跟随末行";
      if (state.pinReviewOk && boxOk) boxOk.scrollTop = boxOk.scrollHeight;
    });
  }
  const pinNoBtn = $("btn-pin-no");
  if (pinNoBtn) {
    pinNoBtn.addEventListener("click", () => {
      state.pinReviewNo = !state.pinReviewNo;
      pinNoBtn.classList.toggle("active", state.pinReviewNo);
      pinNoBtn.textContent = state.pinReviewNo ? "↓ 跟随中" : "↓ 跟随末行";
      if (state.pinReviewNo && boxNo) boxNo.scrollTop = boxNo.scrollHeight;
    });
  }
  const pinMidBtn = $("btn-pin-mid");
  if (pinMidBtn) {
    pinMidBtn.addEventListener("click", () => {
      state.pinReviewMid = !state.pinReviewMid;
      pinMidBtn.classList.toggle("active", state.pinReviewMid);
      pinMidBtn.textContent = state.pinReviewMid ? "↓ 跟随中" : "↓ 跟随末行";
      if (state.pinReviewMid && boxMid) boxMid.scrollTop = boxMid.scrollHeight;
    });
  }
  const resizer = $("review-resizer");
  if (resizer) {
    resizer.addEventListener("mousedown", (e) => {
      e.preventDefault();
      const startY = e.clientY;
      const startH = state.reviewHeight;
      resizer.classList.add("dragging");
      const onMove = (ev) => {
        const nextH = Math.max(64, Math.min(Math.min(520, Math.floor(window.innerHeight * 0.6)), startH + (ev.clientY - startY)));
        state.reviewHeight = nextH;
        const okEl = $("review-box-ok");
        const noEl = $("review-box-no");
        const midEl = $("review-box-mid");
        if (okEl) { okEl.style.height = `${nextH}px`; if (state.pinReviewOk) okEl.scrollTop = okEl.scrollHeight; }
        if (noEl) { noEl.style.height = `${nextH}px`; if (state.pinReviewNo) noEl.scrollTop = noEl.scrollHeight; }
        if (midEl) { midEl.style.height = `${nextH}px`; if (state.pinReviewMid) midEl.scrollTop = midEl.scrollHeight; }
      };
      const onUp = () => {
        resizer.classList.remove("dragging");
        localStorage.setItem("dsf_review_h", String(state.reviewHeight));
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });
  }
}

// ── 将原始事件流归并成“关键节点主线 + 可折叠子代理隔间” ──
function buildTimelineNodes(events) {
  const nodes = [];
  const subGroups = new Map(); // agentLabel -> group node

  for (const ev of events) {
    const t = ev.type;
    const d = ev.data || {};
    const ag = ev.agent || "lead";

    // 子代理隔间：折叠成 1 条主线卡片，内部搜索/重排/抓取/技能全归入 children
    if (t === "subagent_start") {
      const prefix = `${d.agent_type || "subagent"} (${d.context_mode || "isolated"})${d.draft_id ? ` · 副本 ${d.draft_id}` : ""}：`;
      const fullInst = String(d.instruction || "").replace(/\s+/g, " ").trim();
      const grp = {
        kind: "subagent",
        id: ag,
        seq: ev.seq,
        agent: ag,
        title: `${prefix}${clip(fullInst, 64)}`,
        fullTitle: `${prefix}${fullInst}`,
        subline: "运行中…",
        fullSubline: "运行中…",
        status: "running",
        verdict: null,
        offset_ms: ev.offset_ms || 0,
        elapsed_ms: null,
        children: [],
        endSeq: ev.seq,
      };
      subGroups.set(ag, grp);
      nodes.push(grp);
      continue;
    }

    if (t === "subagent_end" && subGroups.has(ag)) {
      const grp = subGroups.get(ag);
      grp.status = d.status || ev.status;
      grp.verdict = d.verdict || null;
      grp.elapsed_ms = ev.elapsed_ms;
      grp.offset_ms = ev.offset_ms || grp.offset_ms;
      grp.endSeq = ev.seq;
      const cands = (d.candidates || []).slice(0, 3).join("、");
      const cids = (d.citation_ids || []).length;
      const errs = Object.keys(d.source_errors || {}).length;
      const shortParts = [];
      const fullParts = [];
      if (d.summary) {
        shortParts.push(clip(d.summary, 96));
        fullParts.push(String(d.summary).trim());
      } else if (cands) {
        shortParts.push(`候选: ${cands}`);
        fullParts.push(`候选: ${(d.candidates || []).join("、")}`);
      }
      if (cids) { shortParts.push(`${cids}条引用`); fullParts.push(`${cids}条引用`); }
      if (errs) { shortParts.push(`⚠${errs}次源报错`); fullParts.push(`⚠${errs}次源报错`); }
      grp.subline = shortParts.join(" · ") || "已完成";
      grp.fullSubline = fullParts.join(" · ") || "已完成";
      continue;
    }

    // 属于某子代理或 hyp:H# verifier 的内部子事件 → 收进该隔间 children（点击才展开）
    if (ag.includes(":") && subGroups.has(ag)) {
      subGroups.get(ag).children.push(ev);
      continue;
    }
    if (ag.startsWith("hyp:") && t !== "hypothesis_verified") {
      if (!subGroups.has(ag)) {
        const isEsc = t === "hypothesis_escalated";
        subGroups.set(ag, {
          kind: "subagent",
          id: ag,
          seq: ev.seq,
          agent: ag,
          title: isEsc ? `猜测核验 ${ag.slice(4)} (升档 verifier 深查中…)` : `猜测核验 ${ag.slice(4)} (轻量快查中…)`,
          subline: isEsc ? "前序无源报错未决，已升档深入 verifier 执行中…" : "单次检索 + 快模型裁决执行中…",
          status: "running",
          verdict: null,
          offset_ms: ev.offset_ms || 0,
          elapsed_ms: null,
          children: [],
          endSeq: ev.seq,
        });
        nodes.push(subGroups.get(ag));
      } else if (t === "hypothesis_escalated") {
        subGroups.get(ag).title = `猜测核验 ${ag.slice(4)} (升档 verifier 深查中…)`;
        subGroups.get(ag).subline = "前序无源报错未决，已升档深入 verifier 执行中…";
      }
      subGroups.get(ag).children.push(ev);
      continue;
    }
    if (t === "hypothesis_verified" && subGroups.has(ag)) {
      const grp = subGroups.get(ag);
      grp.title = ev.title;
      grp.status = d.status || ev.status;
      grp.elapsed_ms = ev.elapsed_ms;
      grp.offset_ms = ev.offset_ms || grp.offset_ms;
      grp.endSeq = ev.seq;
      const rw = (d.rewrite_queries || []).length ? ` ｜ 改写建议: ${d.rewrite_queries.join(" / ")}` : "";
      const prio = d.retry_priority ? " [优先重试]" : "";
      grp.subline = `${d.evidence || ""}${(d.citation_ids || []).length ? ` [${d.citation_ids.join(",")}]` : ""}${prio}${rw}`;
      subGroups.delete(ag); // 允许下一轮重试新建独立卡片
      continue;
    }

    // 主线关键节点
    const isKey = [
      "node_end",
      "lead_turn",
      "hypothesis_verified",
      "hypothesis_added",
      "hypothesis_split",
      "hypothesis_awoken",
      "rejected_clue_added",
      "mentor_review",
      "ledger_revised",
      "middleware_block",
      "middleware_summarize",
      "middleware_repair",
      "checkpoint_restored",
      "skill_load",
    ].includes(t);

    if (isKey) {
      let subline = "";
      let fullSubline = "";
      if (t === "node_end" && ev.span_id === "brief_plan") {
        subline = `硬约束 ${(d.hard_constraints || []).length} 条 · 待验猜测 ${(d.hypotheses || []).length} 条（默认 pending）`;
      } else if (t === "lead_turn") {
        const fullCalls = (d.tool_calls || []).map((c) => {
          const a = c.args || {};
          if (c.name === "task") return `${a.agent_type || "sub"}: ${String(a.instruction || "").replace(/\s+/g, " ").trim()}`;
          if (c.name === "verify_hypothesis") return `核验猜测 ${a.hypothesis_id}` + (a.query ? `（${a.query}）` : "");
          if (c.name === "add_hypothesis") return `新增猜测: ${a.claim || ""}`;
          if (c.name === "submit_answer") return `交卷: ${a.final_answer || ""}`;
          return c.name;
        });
        const shortCalls = (d.tool_calls || []).map((c) => {
          const a = c.args || {};
          if (c.name === "task") return `${a.agent_type || "sub"}: ${clip(a.instruction || "", 56)}`;
          if (c.name === "verify_hypothesis") return `核验猜测 ${a.hypothesis_id}`;
          if (c.name === "add_hypothesis") return `新增猜测: ${clip(a.claim || "", 40)}`;
          if (c.name === "submit_answer") return `交卷: ${a.final_answer || ""}`;
          return c.name;
        });
        fullSubline = fullCalls.join(" ｜ ") || String(d.content || "").trim();
        subline = shortCalls.join(" ｜ ") || clip(d.content || "", 90);
      } else if (t === "node_end" && ev.span_id === "finalize") {
        fullSubline = String(d.rationale || "").trim();
        subline = clip(fullSubline, 110);
      } else if (t === "hypothesis_verified") {
        const rw = (d.rewrite_queries || []).length ? ` ｜ 改写建议: ${d.rewrite_queries.join(" / ")}` : "";
        const prio = d.retry_priority ? " [优先重试]" : "";
        fullSubline = `${d.evidence || ""}${(d.citation_ids || []).length ? ` [${d.citation_ids.join(",")}]` : ""}${prio}${rw}`;
        subline = fullSubline;
      } else if (t === "hypothesis_split") {
        fullSubline = `剩余未证实部分「${d.child?.claim || ""}」已暂放，遇新线索自动唤起`;
        subline = `剩余未证实部分「${clip(d.child?.claim || "", 64)}」已暂放，遇新线索自动唤起`;
      } else if (t === "hypothesis_awoken") {
        fullSubline = `新线索命中：${(d.hits || []).join("、")}，已重新激活为 pending`;
        subline = fullSubline;
      } else if (t === "rejected_clue_added") {
        fullSubline = `确凿反证 ${(d.citation_ids || []).join(",")}：${d.reason || ""}`;
        subline = `确凿反证 ${(d.citation_ids || []).join(",")}：${clip(d.reason || "", 90)}`;
      } else if (t === "mentor_review") {
        // MEN 卡片只展示实际改账本动作与额外干预/纠偏信息，不播报新增的待验猜测（propose）
        const opNameMap = { merge: "合并", demote: "标疑下架", replace: "替换修正", rehabilitate: "平反", recheck: "关联复核" };
        const changeOps = (d.applied_ops || []).filter((op) => op && op.op !== "propose");
        const parts = [];
        if (d.target_entity) parts.push(`指代目标：${d.target_entity}`);
        if (changeOps.length) {
          parts.push(`改动：${changeOps.map((op) => {
            const tgt = op.target_id || (op.target_ids || []).join("+") || op.pattern || "";
            return `${opNameMap[op.op] || op.op} ${tgt}`.trim();
          }).join("、")}`);
        }
        if (d.guidance) parts.push(`动作/引导：${d.guidance}`);
        else if (d.method_advice) parts.push(`检索建议：${d.method_advice}`);
        if ((d.issues || []).length) parts.push(`问题(${d.issues.length})：${d.issues.join("；")}`);
        if (!parts.length) parts.push(d.reason || "继续观察，无额外动作");
        fullSubline = parts.join(" ｜ ");
        subline = clip(fullSubline, 118);
      } else if (t === "ledger_revised") {
        if (d.op === "propose") continue;
        fullSubline = `${d.reason || ""}${(d.citation_ids || []).length ? ` [${d.citation_ids.join(",")}]` : ""}`;
        subline = clip(fullSubline, 100);
      } else if (t === "hypothesis_added") {
        fullSubline = `映射约束：${d.mapped_constraint || "—"}`;
        subline = fullSubline;
      } else if (t === "middleware_block") {
        fullSubline = d.issues ? d.issues.join("；") : d.reason || "";
        subline = clip(fullSubline, 100);
      }
      nodes.push({
        kind: "key",
        id: `ev_${ev.seq}`,
        seq: ev.seq,
        endSeq: ev.seq,
        agent: ag,
        type: t,
        title: ev.title,
        subline,
        fullSubline: fullSubline || subline,
        status: ev.status,
        offset_ms: ev.offset_ms || 0,
        elapsed_ms: ev.elapsed_ms,
        children: [],
      });
    }
  }
  return nodes;
}

function renderTraceList() {
  const el = $("trace-list");
  const d = state.detail;
  if (!d) { el.innerHTML = ""; return; }
  const allEvents = d.events || [];
  const maxOffset = Math.max(100, ...allEvents.map((e) => (e.offset_ms || 0) + (e.elapsed_ms || 0)));

  // 护栏/修订/报错筛选：直接扁平列相关事件
  if (state.filter === "guardrail") {
    const filtered = allEvents.filter(
      (e) =>
        e.type.startsWith("middleware") ||
        e.type.startsWith("brief_") ||
        e.status === "warn" ||
        e.status === "error" ||
        (e.type === "search_batch" && e.data?.source_errors && Object.keys(e.data.source_errors).length)
    );
    $("trace-count").textContent = `${filtered.length} 条护栏/修订/报错`;
    el.innerHTML = filtered.length
      ? filtered.map((ev) => renderFlatRow(ev, maxOffset, false)).join("")
      : `<div class="muted-empty" style="text-align:center;">暂无护栏拦截、简报修订或报错记录</div>`;
    bindRowClicks(el);
    return;
  }

  const nodes = buildTimelineNodes(allEvents);
  const expandAll = state.filter === "all";
  $("trace-count").textContent = `${nodes.length} 个关键节点（共 ${allEvents.length} 条明细）`;
  if (!nodes.length) {
    el.innerHTML = `<div class="muted-empty" style="text-align:center;">等待首个关键节点…</div>`;
    return;
  }

  const parts = [];
  for (const node of nodes) {
    const dur = Math.max(0, node.elapsed_ms || 0);
    const startOff = Math.max(0, (node.offset_ms || 0) - dur);
    const leftPct = Math.min(96, (startOff / maxOffset) * 100);
    const widthPct = Math.max(2, (dur / maxOffset) * 100);
    const barCls = node.status === "error" ? "error"
      : ["warn", "timed_out", "budget_blocked"].includes(node.status) ? "warn"
      : node.agent.startsWith("explorer") ? "explorer"
      : node.agent.startsWith("verifier") ? "verifier"
      : node.agent === "mentor" ? "mentor"
      : "lead";

    const hasChildren = node.children && node.children.length > 0;
    const isExpanded = hasChildren && (expandAll || state.expandedGroups.has(node.id));
    const isActive = state.selectedSeq === node.endSeq || state.selectedSeq === node.seq;
    const caret = hasChildren
      ? `<button class="caret-btn" data-toggle-group="${esc(node.id)}" title="展开/折叠内部步骤">${isExpanded ? "▾" : "▸"}</button>`
      : `<span style="width:18px;display:inline-block;flex-shrink:0;"></span>`;
    const childCount = hasChildren ? `<span class="badge b-muted">${node.children.length}步</span>` : "";
    const verdictBadge = node.verdict ? statusBadge(node.verdict) : "";
    const stBadge = node.kind === "subagent" ? statusBadge(node.status) : "";

    parts.push(`
      <div class="trace-row key-group ${isActive ? "active" : ""}" data-seq="${node.endSeq}" data-group-id="${hasChildren ? esc(node.id) : ""}">
        <div style="min-width:0;">
          <div class="trace-title-cell">
            ${caret}
            ${agentBadge(node.agent)}
            <span class="trace-title" style="font-weight:500;" title="${esc(node.fullTitle || node.title)}">${esc(isActive ? (node.fullTitle || node.title) : node.title)}</span>
            ${stBadge} ${verdictBadge} ${childCount}
          </div>
          ${(isActive ? (node.fullSubline || node.subline) : node.subline)
            ? `<div class="trace-subline" style="padding-left:25px;" title="${esc(node.fullSubline || node.subline)}">${esc(isActive ? (node.fullSubline || node.subline) : node.subline)}</div>`
            : ""}
        </div>
        <div class="wf-track">
          <div class="wf-bar ${barCls}" style="left:${leftPct.toFixed(1)}%;width:${widthPct.toFixed(1)}%"></div>
        </div>
        <div class="wf-ms">${fmtMs(node.elapsed_ms)}</div>
      </div>
    `);

    if (isExpanded) {
      parts.push(`<div class="child-stack">${node.children.map((ch) => renderFlatRow(ch, maxOffset, true)).join("")}</div>`);
    }
  }
  el.innerHTML = parts.join("");
  bindRowClicks(el);
}

function renderFlatRow(ev, maxOffset, nested) {
  const dur = Math.max(0, ev.elapsed_ms || 0);
  const startOff = Math.max(0, (ev.offset_ms || 0) - dur);
  const leftPct = Math.min(96, (startOff / maxOffset) * 100);
  const widthPct = Math.max(2, (dur / maxOffset) * 100);
  const barCls = ev.status === "error" ? "error"
    : ev.status === "warn" ? "warn"
    : ev.agent.startsWith("explorer") ? "explorer"
    : ev.agent.startsWith("verifier") ? "verifier"
    : "lead";
  const active = ev.seq === state.selectedSeq ? "active" : "";
  return `
    <div class="trace-row ${nested ? "nested" : ""} ${active}" data-seq="${ev.seq}">
      <div class="trace-title-cell">
        ${statusBadge(ev.status)}
        <span class="trace-title" title="${esc(ev.title)}">${esc(ev.title)}</span>
      </div>
      <div class="wf-track">
        <div class="wf-bar ${barCls}" style="left:${leftPct.toFixed(1)}%;width:${widthPct.toFixed(1)}%"></div>
      </div>
      <div class="wf-ms">${fmtMs(ev.elapsed_ms)}</div>
    </div>
  `;
}

function bindRowClicks(el) {
  el.querySelectorAll("[data-toggle-group]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const gid = btn.dataset.toggleGroup;
      if (state.expandedGroups.has(gid)) state.expandedGroups.delete(gid);
      else state.expandedGroups.add(gid);
      renderTraceList();
    });
  });
  el.querySelectorAll(".trace-row").forEach((row) => {
    row.addEventListener("click", () => {
      const gid = row.dataset.groupId;
      if (gid && state.filter === "key") {
        if (state.expandedGroups.has(gid)) state.expandedGroups.delete(gid);
        else state.expandedGroups.add(gid);
      }
      state.selectedSeq = Number(row.dataset.seq);
      renderTraceList();
      renderInspector();
    });
  });
}

function renderInspector() {
  const d = state.detail;
  if (!d) {
    $("inspector-detail").innerHTML = `<div class="muted-empty">点击中间任意关键节点查看详情与展开明细</div>`;
    $("inspector-rerank").innerHTML = "";
    $("inspector-citations").innerHTML = "";
    $("inspector-resume").innerHTML = "";
    return;
  }

  const sel = d.events.find((e) => e.seq === state.selectedSeq) || d.events[d.events.length - 1];
  if (sel) {
    if (sel.type === "run_end" && d.metrics && Object.keys(d.metrics).length) {
      renderRunEndMetricsInspector($("inspector-detail"), sel, d);
    } else {
      $("inspector-detail").innerHTML = `
        <div class="sec-title">选中节点</div>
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
  }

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
          body: JSON.stringify({ parent_run_id: d.meta.run_id, checkpoint_step: btn.dataset.step, ...readRunLimits() }),
        });
        await pollUntilStarted(prevTop);
      } catch (err) {
        alert(err.message);
      }
    });
  });
}

function pctTxt(v) {
  return v === null || v === undefined ? "—" : `${(Number(v) * 100).toFixed(1)}%`;
}

function numTxt(v, digits = 3) {
  return v === null || v === undefined ? "—" : Number(v).toFixed(digits);
}

function renderBarRow(label, valueTxt, ratio, cls = "") {
  const w = Math.max(0, Math.min(100, (Number(ratio) || 0) * 100)).toFixed(0);
  return `
    <div class="m-bar-row">
      <div class="m-bar-head"><span>${esc(label)}</span><strong>${esc(valueTxt)}</strong></div>
      <div class="m-bar-bg"><div class="m-bar-fill ${cls}" style="width:${w}%"></div></div>
    </div>
  `;
}

function renderRunEndMetricsInspector(el, sel, detail) {
  const m = detail.metrics || {};
  const rd = m.rc_detail || null;
  const fd = m.faith_detail || null;
  const cost = m.cost || {};
  const emBadge = m.em === true ? `<span class="badge b-ok">EM ✓</span>`
    : m.sem === true ? `<span class="badge b-warn">语义 ✓</span>`
    : m.abstained ? `<span class="badge b-warn">留空拒答</span>`
    : m.em === false ? `<span class="badge b-err">EM ✗</span>`
    : `<span class="badge b-muted">无真值</span>`;

  const stopBadge = m.overshoot ? `<span class="badge b-warn">过冲未停</span>`
    : (m.status === "completed" && m.em === true) ? `<span class="badge b-ok">答对即停</span>`
    : (m.status === "budget_exhausted" && m.abstained) ? `<span class="badge b-warn">熔断留空</span>`
    : m.status === "budget_exhausted" ? `<span class="badge b-warn">预算耗尽</span>`
    : statusBadge(m.status);

  const costTxt = cost.exact
    ? `¥${Number(cost.rmb || 0).toFixed(3)}（闲时实测 · 缓存 ${pctTxt(cost.cache_hit_rate)}）`
    : `¥${Number(cost.rmb_low || 0).toFixed(3)}~${Number(cost.rmb_high || 0).toFixed(3)}（闲时估算）`;

  const rcReqs = (rd && Array.isArray(rd.requirements) ? rd.requirements : []);
  const rcReqsHtml = rcReqs.length
    ? `<div class="m-detail-list">${rcReqs.map((it) => `
        <div class="m-detail-item ${it.supported ? "ok" : "err"}">
          <span class="m-ico">${it.supported ? "✓" : "✗"}</span>
          <div><div>${esc(it.req)}</div>${it.reason ? `<div class="m-sub-reason">${esc(it.reason)}</div>` : ""}</div>
        </div>`).join("")}</div>`
    : "";

  const faithClaims = (fd && Array.isArray(fd.claims) ? fd.claims : []);
  const faithUnsup = faithClaims.filter((c) => !c.supported);
  const faithHtml = faithClaims.length
    ? `<div class="m-detail-list">${(faithUnsup.length ? faithUnsup : faithClaims.slice(0, 4)).map((it) => `
        <div class="m-detail-item ${it.supported ? "ok" : "err"}">
          <span class="m-ico">${it.supported ? "✓" : "✗"}</span>
          <div><div>${esc(it.claim)}</div>${it.reason ? `<div class="m-sub-reason">${esc(it.reason)}</div>` : ""}</div>
        </div>`).join("")}</div>`
    : "";

  const analysis = Array.isArray(m.analysis) ? m.analysis : [];
  const analysisHtml = analysis.length
    ? `<div class="card m-card">
        <div class="m-card-head"><strong>客观诊断分析</strong></div>
        <div class="m-analysis-list">${analysis.map((n) => `
          <div class="m-analysis-item ${esc(n.level || "muted")}">• ${esc(n.text)}</div>`).join("")}
        </div>
      </div>`
    : "";

  const judgeBtnLabel = (rd || fd) ? "重新运行 RAGAS 核查" : "运行 RAGAS 核查";

  el.innerHTML = `
    <div class="sec-title">选中节点</div>
    <div class="card">
      <div class="kv-grid">
        <div class="kv-k">类型</div><div class="kv-v">${esc(sel.type)}</div>
        <div class="kv-k">状态</div><div>${statusBadge(sel.status)} ${emBadge}</div>
        <div class="kv-k">耗时 / 时间</div><div class="kv-v">${fmtMs(sel.elapsed_ms)} · ${esc(fmtShortTime(sel.ts))}</div>
      </div>
    </div>

    <div class="m-toolbar">
      <span class="sec-title" style="margin:0;">5 层主流指标与分析</span>
      <button type="button" class="btn btn-ghost m-judge-btn" id="btn-run-ragas">${esc(judgeBtnLabel)}</button>
    </div>

    ${analysisHtml}

    <div class="card m-card">
      <div class="m-card-head"><strong>1. 终局结果 · EM</strong>${emBadge}</div>
      <div class="kv-grid">
        <div class="kv-k">模型答案</div><div class="kv-v">${esc(m.final_answer || "（留空）")}</div>
        <div class="kv-k">参考答案</div><div class="kv-v">${esc(m.ground_truth || "—")}</div>
        <div class="kv-k">语义 / 引用</div><div class="kv-v">${m.sem === true ? "语义 ✓" : (m.sem === false ? "语义 ✗" : "—")} · ${m.citation_ok ? "citation_ok ✓" : "待核"}</div>
      </div>
      <div class="m-explain">通俗说明：<strong>EM</strong> 是去掉标点、空格和大小写后，看答案和标准答案是不是一模一样（有没有最终答对）；<strong>语义</strong>允许译名或写法不同但意思一致；<strong>citation_ok</strong> 只检查引用编号确实存在，不检查内容真支撑。</div>
    </div>

    <div class="card m-card">
      <div class="m-card-head"><strong>2. 检索质量 · RC / CP / F1</strong></div>
      ${rd && m.rc_llm !== null
        ? renderBarRow(`Context Recall (RAGAS ${rd.supported}/${rd.total})`, numTxt(m.rc_llm), m.rc_llm, m.rc_llm >= 1 ? "ok" : (m.rc_llm >= 0.5 ? "warn" : "err"))
        : renderBarRow("Context Recall (待 Judge)", `字符串代理 ${m.rc_str === 1 ? "1 (可能虚高)" : "0"}`, m.rc_str || 0, "warn")}
      <div class="m-explain"><strong>RC（召回率）</strong>：把“推出答案必需的关键证据”拆成几条，看搜回来的内容找齐了几成；越接近 1.0 漏抓越少。</div>
      ${renderBarRow(`Context Precision (AP · ${m.fc_rel || 0}/${m.fc_tot || 0})`, `${numTxt(m.cp_ap)} · 命中 ${pctTxt(m.cp_rate)}`, m.cp_ap, m.cp_ap >= 0.8 ? "ok" : (m.cp_ap >= 0.5 ? "warn" : "err"))}
      <div class="m-explain"><strong>CP（精确度）</strong>：抓回来的网页里有多少真有用，且<strong>越早抓到有用的分越高</strong>；噪音越多或好证据越靠后，分就越低。</div>
      ${m.f1 !== null ? `<div class="m-note">单题参考 F1：<strong>${numTxt(m.f1)}</strong>（跨题数据集均值更具统计意义）${rd?.truncated ? " · ⚠ 证据超窗已截断" : ""}</div>` : ""}
      <div class="m-explain"><strong>F1</strong>：把“找全没（RC）”和“噪音多不多（CP）”合成一个平衡分；单题只作参考，看整批题的平均值最准。</div>
      ${rcReqsHtml}
    </div>

    <div class="card m-card">
      <div class="m-card-head"><strong>3. 忠实度 · Faithfulness</strong>${fd ? `<span class="badge ${m.faith >= 0.85 ? "b-ok" : "b-warn"}">${fd.supported}/${fd.total}</span>` : `<span class="badge b-muted">待核查</span>`}</div>
      ${fd && m.faith !== null
        ? renderBarRow("原子陈述被引用支撑比例", numTxt(m.faith), m.faith, m.faith >= 0.85 ? "ok" : (m.faith >= 0.6 ? "warn" : "err"))
        : `<div class="m-note">点击上方「运行 RAGAS 核查」，按原子陈述逐条核对引用支撑（结果会缓存在本地）。</div>`}
      <div class="m-explain"><strong>Faithfulness（忠实度）</strong>：把答案和理由拆成一句句事实，逐句看引用原文能不能真正支撑它，防瞎编、防脑补；越接近 1.0 越老实。</div>
      ${faithHtml ? `<div class="m-note" style="margin-top:6px;">${faithUnsup.length ? `未获引用充分支撑的陈述（${faithUnsup.length} 条）：` : "抽查陈述明细："}</div>${faithHtml}` : ""}
    </div>

    <div class="card m-card">
      <div class="m-card-head"><strong>4. 轨迹 · Stopping & Compactness</strong>${stopBadge}</div>
      <div class="kv-grid">
        <div class="kv-k">首次命中→停</div><div class="kv-v">${m.first_hit_round ? `R${m.first_hit_round} (fc#${m.first_fc_hit})` : "未命中"} → R${m.lead_steps || 0}</div>
        <div class="kv-k">工具 / 子代理</div><div class="kv-v">${m.total_tool_calls || 0} 次 · ${m.sub_cnt || 0} 个隔间（${pctTxt(m.sub_tok_pct)} tok）</div>
        <div class="kv-k">缓存 / 证据量</div><div class="kv-v">url_cache ${m.cache_hits || 0} 次 · ${Number(m.ctx_chars || 0).toLocaleString()} 字</div>
      </div>
      <div class="m-explain"><strong>Stopping（停止行为）</strong>：看它是不是“该停就停”——答对立刻收工最好；早就找到答案却接着乱搜叫“过冲未停”；跑光额度仍没结论叫“预算耗尽”。<br/><strong>Compactness（紧凑度）</strong>：看过程省不省力，包括轮次、工具次数、子代理吃掉多少字量（Token），以及缓存免掉了几次重复抓网页。</div>
    </div>

    <div class="card m-card">
      <div class="m-card-head"><strong>5. 效率 · 延迟与成本</strong></div>
      <div class="kv-grid">
        <div class="kv-k">延迟</div><div class="kv-v">${Number(m.elapsed_s || 0).toFixed(1)}s</div>
        <div class="kv-k">Token</div><div class="kv-v">${Number(m.total_tokens || 0).toLocaleString()}（in ${Number(m.input_tokens || 0).toLocaleString()} / out ${Number(m.output_tokens || 0).toLocaleString()}）</div>
        <div class="kv-k">估算/实测成本</div><div class="kv-v">${esc(costTxt)}</div>
      </div>
      <div class="m-explain"><strong>延迟</strong>：从开始到出答案一共等了多少秒。<br/><strong>成本</strong>：这道题按字量（Token）和缓存命中折合的人民币；新跑的题会按 DeepSeek 实际缓存命中精确计价，旧记录按闲时区间估算（未命中 ¥1/M、命中 ¥0.02/M、输出 ¥4/M，工作日高峰 ×2）。</div>
    </div>

    <details class="m-raw-details">
      <summary>查看原始 run_end JSON 载荷</summary>
      <pre class="json-box" style="margin-top:8px;">${esc(JSON.stringify(sel.data, null, 2))}</pre>
    </details>
  `;

  const btn = $("btn-run-ragas");
  if (btn) {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      btn.textContent = "核查中…";
      try {
        const res = await fetchJSON(`/api/runs/${encodeURIComponent(detail.meta.run_id)}/eval-metrics`, { method: "POST" });
        if (state.detail && state.detail.meta.run_id === detail.meta.run_id) {
          state.detail.metrics = res.metrics;
          renderInspector();
        }
      } catch (err) {
        alert(`RAGAS 核查失败：${err.message}`);
        btn.disabled = false;
        btn.textContent = judgeBtnLabel;
      }
    });
  }
}

function readRunLimits() {
  const maxSteps = Math.max(1, Math.min(200, Number($("max-steps-input").value || 18)));
  const maxTools = Math.max(1, Math.min(500, Number($("max-tools-input").value || 45)));
  return { max_total_steps: maxSteps, max_total_tool_calls: maxTools };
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

function switchLeftTab(tab) {
  state.leftTab = tab;
  state.showLineage = tab === "lineage";
  document.querySelectorAll("[data-left-tab]").forEach((b) => b.classList.toggle("active", b.dataset.leftTab === tab));
  $("left-runs-view").classList.toggle("hidden", tab !== "runs");
  $("left-matrix-view").classList.toggle("hidden", tab !== "matrix");
  $("left-lineage-view").classList.toggle("hidden", tab !== "lineage");

  const showLin = state.showLineage;
  $("lineage-panel").classList.toggle("hidden", !showLin);
  $("run-header").classList.toggle("hidden", showLin);
  $("trace-list").classList.toggle("hidden", showLin);
  if (showLin) {
    $("trace-toolbar").classList.add("hidden");
    loadAndRenderLineage();
  } else {
    $("trace-toolbar").classList.toggle("hidden", !state.detail);
  }
}

async function loadAndRenderLineage() {
  const lp = $("lineage-panel");
  const ll = $("left-lineage-view");
  if (!state.lineage) {
    lp.innerHTML = `<div class="empty-hero"><h2>正在读取版本血缘图…</h2></div>`;
  }
  try {
    const data = await fetchJSON("/api/lineage");
    state.lineage = data;
    if (!state.lineageSelectedVer && data.latest_version) {
      state.lineageSelectedVer = data.latest_version;
    }
    renderLineageViews();
  } catch (err) {
    lp.innerHTML = `<div class="empty-hero"><h2>血缘图加载失败</h2><p>${esc(err.message)}</p></div>`;
    ll.innerHTML = `<div class="inspector-body muted-empty">当前服务版本暂不支持 /api/lineage（重启后生效）。</div>`;
  }
}

function kindBadge(kind) {
  const map = {
    feat: ["b-exp", "feat"],
    fix: ["b-warn", "fix"],
    chore: ["b-muted", "chore"],
    refactor: ["b-ver", "refactor"],
    perf: ["b-ok", "perf"],
  };
  const [cls, label] = map[kind] || ["b-muted", kind || "commit"];
  return `<span class="badge ${cls}">${esc(label)}</span>`;
}

function fmtShortTime(iso) {
  if (!iso) return "";
  const m = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})/);
  return m ? `${m[2]}-${m[3]} ${m[4]}` : String(iso).slice(0, 16);
}

function fmtInlineMd(s) {
  return esc(s)
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/`([^`]+)`/g, "<code>$1</code>");
}

function renderLineageViews() {
  const data = state.lineage;
  const lp = $("lineage-panel");
  const ll = $("left-lineage-view");
  if (!data) return;

  const allNodes = data.nodes || [];
  const nodeByVer = new Map(allNodes.map((n) => [n.version, n]));
  const baseVisible = state.lineageOnlyWithRuns ? allNodes.filter((n) => n.run_count > 0) : allNodes;

  // 按 v0.x 系列分组（最新系列默认展开，旧系列默认折叠，点击系列行展开/折叠其小版本）
  const famGroupsMap = new Map();
  for (const n of baseVisible) {
    const fam = versionFamily(n.version);
    if (!famGroupsMap.has(fam)) famGroupsMap.set(fam, []);
    famGroupsMap.get(fam).push(n);
  }
  const famOrder = [...famGroupsMap.keys()].sort(cmpFamilyDesc);
  if (!state.lineageInitFamilies && famOrder.length) {
    state.lineageExpandedFamilies = new Set([famOrder[0]]);
    state.lineageInitFamilies = true;
  }

  // 构建混排渲染行：每个 v0.x 一条主干系列头，展开后紧跟它的 v0.x.y 子节点
  const displayRows = [];
  for (const fam of famOrder) {
    const members = famGroupsMap.get(fam) || [];
    const famOpen = state.lineageExpandedFamilies.has(fam);
    displayRows.push({ type: "family", id: `fam:${fam}`, fam, members, famOpen });
    if (famOpen) {
      for (const n of members) {
        displayRows.push({ type: "version", id: n.version, fam, node: n });
      }
    }
  }

  const visibleNodes = baseVisible;
  const visibleSet = new Set(visibleNodes.map((n) => n.version));

  // 当启用“仅看有运行记录的版本”时，压缩跳过中间空版本，保持祖先→后代连线不断裂
  const visibleEdges = [];
  if (!state.lineageOnlyWithRuns) {
    for (const e of data.edges || []) {
      if (visibleSet.has(e.from) && visibleSet.has(e.to)) visibleEdges.push(e);
    }
  } else {
    const edgeSeen = new Set();
    for (const n of visibleNodes) {
      const seen = new Set();
      const queue = [...(n.parents || [])];
      while (queue.length) {
        const p = queue.shift();
        if (seen.has(p) || !nodeByVer.has(p)) continue;
        seen.add(p);
        if (visibleSet.has(p)) {
          const k = `${p}->${n.version}`;
          if (!edgeSeen.has(k)) {
            edgeSeen.add(k);
            visibleEdges.push({ from: p, to: n.version });
          }
        } else {
          queue.push(...(nodeByVer.get(p).parents || []));
        }
      }
    }
  }

  const selVer = visibleSet.has(state.lineageSelectedVer)
    ? state.lineageSelectedVer
    : (visibleNodes[0]?.version || "");
  state.lineageSelectedVer = selVer;
  const selNode = nodeByVer.get(selVer) || null;
  const relEdges = new Set();
  const relNodes = new Set(selVer ? [selVer] : []);
  if (selVer) {
    for (const e of visibleEdges) {
      if (e.from === selVer || e.to === selVer) {
        relEdges.add(`${e.from}->${e.to}`);
        relNodes.add(e.from);
        relNodes.add(e.to);
      }
    }
  }

  // 左栏：精简统计与 v0.x 系列导航
  const crossResumes = (data.resume_edges || []).filter((e) => e.parent_version !== e.child_version && e.parent_version !== "unknown");
  ll.innerHTML = `
    <div class="matrix-summary">
      <div class="kpi"><div class="kpi-val">${famOrder.length}</div><div class="kpi-lbl">v0.x 系列</div></div>
      <div class="kpi"><div class="kpi-val">${data.total_versions || 0}</div><div class="kpi-lbl">小版本</div></div>
      <div class="kpi"><div class="kpi-val">${data.total_runs || 0}</div><div class="kpi-lbl">累计运行</div></div>
    </div>
    <div class="lin-side-controls">
      <label class="lin-toggle">
        <input type="checkbox" id="chk-lin-only-runs" ${state.lineageOnlyWithRuns ? "checked" : ""} />
        <span>仅看有运行记录的版本</span>
      </label>
      <div style="display:flex;gap:6px;margin-top:6px;">
        <button type="button" class="btn btn-ghost" id="btn-lin-expand-all" style="flex:1;">${famOrder.every((f) => state.lineageExpandedFamilies.has(f)) ? "折叠旧系列" : "展开全部"}</button>
        <button type="button" class="btn btn-ghost" id="btn-lin-back-left" style="flex:1;">← 返回历史</button>
      </div>
    </div>
    <div class="lin-side-list">
      ${famOrder
        .map((fam) => {
          const members = famGroupsMap.get(fam) || [];
          const famRuns = members.reduce((acc, m) => acc + (m.run_count || 0), 0);
          const famOpen = state.lineageExpandedFamilies.has(fam);
          return `
            <div class="lin-side-row fam ${famOpen ? "active" : ""}" data-lin-fam-toggle="${esc(fam)}">
              <span class="fam-title">${famOpen ? "▾" : "▸"} ${esc(fam)}</span>
              <span class="lin-side-title">${members.length} 个小版本</span>
              <span class="ver-stats">${famRuns ? `${famRuns}次` : "—"}</span>
            </div>
          `;
        })
        .join("")}
    </div>
    ${crossResumes.length ? `<div class="baseline-note">检测到 <strong>${crossResumes.length}</strong> 次跨版本续跑，点击对应版本节点可查看来源。</div>` : ""}
  `;

  // 中栏：分层 SVG 血缘树（第 0 列是 v0.x 主干，展开的子版本沿第 1 列挂载，父子关系一目了然）
  const rowH = 54;
  const famH = 44;
  const rowTop = [];
  let yCursor = 0;
  for (const r of displayRows) {
    const h = r.type === "family" ? famH : rowH;
    rowTop.push({ top: yCursor, mid: yCursor + h / 2, h });
    yCursor += h;
  }
  const svgW = 54;
  const svgH = Math.max(famH, yCursor);
  const trunkX = 16;
  const subX = 38;

  const edgeParts = [];
  const famRowIdx = displayRows
    .map((r, i) => (r.type === "family" ? i : -1))
    .filter((i) => i >= 0);
  // 主干连线：v0.7 ── v0.6 ── v0.5 ── ...
  for (let i = 0; i < famRowIdx.length - 1; i++) {
    const y1 = rowTop[famRowIdx[i]].mid;
    const y2 = rowTop[famRowIdx[i + 1]].mid;
    edgeParts.push(`<path d="M ${trunkX} ${y1} L ${trunkX} ${y2}" class="lin-edge trunk" />`);
  }
  // 展开系列内的子节点分支连线：trunkX → subX 纵向串联，再连向每个子节点
  const dotParts = [];
  displayRows.forEach((r, i) => {
    const { mid } = rowTop[i];
    if (r.type === "family") {
      const isLatestFam = r.fam === famOrder[0];
      const hasRun = r.members.some((m) => m.run_count > 0);
      if (r.famOpen) {
        const lastChildIdx = i + r.members.length;
        if (lastChildIdx > i && rowTop[lastChildIdx]) {
          edgeParts.push(
            `<path d="M ${trunkX} ${mid} C ${trunkX} ${mid + 16}, ${subX} ${mid + 6}, ${subX} ${rowTop[i + 1].mid}" class="lin-edge hot" />`
          );
          if (lastChildIdx > i + 1) {
            edgeParts.push(
              `<path d="M ${subX} ${rowTop[i + 1].mid} L ${subX} ${rowTop[lastChildIdx].mid}" class="lin-edge hot" />`
            );
          }
        }
      }
      dotParts.push(`<circle cx="${trunkX}" cy="${mid}" r="6.5" class="lin-dot ${isLatestFam ? "latest" : (hasRun ? "has-run" : "")}" data-lin-fam-toggle="${esc(r.fam)}"><title>${esc(r.fam)} 系列（点击展开/折叠）</title></circle>`);
    } else {
      const n = r.node;
      const isSel = n.version === selVer;
      const isLatest = n.version === data.latest_version;
      const cls = isSel ? "sel" : (n.running > 0 ? "live" : (isLatest ? "latest" : (n.run_count > 0 ? "has-run" : "")));
      dotParts.push(`<circle cx="${subX}" cy="${mid}" r="${isSel ? 5.5 : 4.2}" class="lin-dot ${cls}" data-lin-ver="${esc(n.version)}"><title>${esc(n.version)} · ${esc(n.short_sha)}</title></circle>`);
    }
  });
  const pathsHtml = edgeParts.join("");
  const dotsHtml = dotParts.join("");

  const rowsHtml = displayRows
    .map((r, i) => {
      const { h } = rowTop[i];
      if (r.type === "family") {
        const isLatestFam = r.fam === famOrder[0];
        const totalRuns = r.members.reduce((a, m) => a + (m.run_count || 0), 0);
        const totalOk = r.members.reduce((a, m) => a + (m.passed || 0), 0);
        const totalBud = r.members.reduce((a, m) => a + (m.budget_exhausted || 0), 0);
        const rangeTxt = r.members.length > 1
          ? `${r.members[r.members.length - 1].version} → ${r.members[0].version}`
          : (r.members[0]?.version || "");
        const stParts = [`${r.members.length}版`];
        if (totalRuns) stParts.push(`${totalRuns}次`);
        if (totalOk) stParts.push(`✓${totalOk}`);
        if (totalBud) stParts.push(`熔${totalBud}`);
        return `
          <div class="lin-fam-row ${r.famOpen ? "open" : ""}" style="height:${h}px" data-lin-fam-toggle="${esc(r.fam)}">
            <div class="lin-node-top">
              <span class="ver-caret">${r.famOpen ? "▾" : "▸"}</span>
              <span class="fam-title">${esc(r.fam)}</span>
              ${isLatestFam ? `<span class="badge b-run">最新系列</span>` : ""}
              <span class="lin-sha">${esc(rangeTxt)}</span>
              <span class="lin-date"></span>
              <span class="lin-stat-pill ${totalRuns ? "on" : ""}">${esc(stParts.join(" · "))}</span>
            </div>
          </div>
        `;
      }
      const n = r.node;
      const isSel = n.version === selVer;
      const isRel = relNodes.has(n.version);
      const isLatest = n.version === data.latest_version;
      const stats = [];
      if (n.run_count) stats.push(`${n.run_count}次`);
      if (n.passed) stats.push(`✓${n.passed}`);
      if (n.budget_exhausted) stats.push(`熔${n.budget_exhausted}`);
      if (n.running) stats.push(`运行${n.running}`);
      const resumeChip = (n.resumed_from_versions || []).length
        ? `<span class="badge b-men" title="含跨版本续跑记录">续自 ${esc(n.resumed_from_versions.join("/"))}</span>`
        : "";
      return `
        <div class="lin-node-row sub ${isSel ? "active" : (isRel ? "related" : "")}" style="height:${h}px" data-lin-ver="${esc(n.version)}">
          <div class="lin-node-top">
            <span class="ver-title">${esc(n.version)}</span>
            ${isLatest ? `<span class="badge b-run">最新</span>` : ""}
            ${kindBadge(n.kind)}
            <code class="lin-sha">${esc(n.short_sha)}</code>
            ${resumeChip}
            <span class="lin-date">${esc(fmtShortTime(n.date))}</span>
            <span class="lin-stat-pill ${n.run_count ? "on" : ""}">${esc(stats.length ? stats.join(" · ") : "未实跑")}</span>
          </div>
          <div class="lin-node-title">${esc(n.title)}${(n.details || []).length ? ` <span class="lin-more-hint">（点开看 ${n.details.length} 条详情）</span>` : ""}</div>
        </div>
      `;
    })
    .join("");

  let detailHtml = "";
  if (selNode) {
    const pLinks = (selNode.parents || []).map((p) => `<button type="button" class="lin-rel-btn" data-lin-ver="${esc(p)}">← ${esc(p)}</button>`).join(" ") || `<span class="review-empty">起始基线版本</span>`;
    const cLinks = (selNode.children || []).map((c) => `<button type="button" class="lin-rel-btn" data-lin-ver="${esc(c)}">${esc(c)} →</button>`).join(" ") || `<span class="review-empty">当前最新版本</span>`;
    const runChips = (selNode.runs_brief || []).length
      ? selNode.runs_brief.map((r) => {
          const mark = r.exact_match === true || r.semantic_match === true ? "✓" : r.status === "budget_exhausted" ? "熔" : r.status === "running" ? "…" : "·";
          const cls = r.exact_match === true || r.semantic_match === true ? "ok" : r.status === "running" ? "run" : "";
          return `<button type="button" class="lin-run-btn ${cls}" data-jump-run="${esc(r.run_id)}" title="${esc(r.run_id)}">${esc(r.question_id)} ${mark} ${esc(fmtMs(r.elapsed_ms))}</button>`;
        }).join("")
      : `<span class="review-empty">该版本暂无实跑记录</span>`;
    const resumesHere = (data.resume_edges || []).filter((e) => e.child_version === selNode.version || e.parent_version === selNode.version);
    const resumeHtml = resumesHere.length
      ? `<div class="lin-detail-row"><span class="kv-k">续跑血缘</span><div class="lin-chips-wrap">${resumesHere.slice(0, 12).map((e) => `<span class="badge b-muted">${esc(e.parent_version)}/${esc(e.child_qid)} → ${esc(e.child_version)} @ ${esc(e.step || "cp")}</span>`).join("")}</div></div>`
      : "";
    const detailsList = selNode.details || [];
    const detailsHtml = detailsList.length
      ? `<details class="lin-details-box" open>
          <summary class="lin-details-summary">详细改进说明（${detailsList.length} 条 · 来源：${esc(selNode.detail_source || "文档")}）</summary>
          <ul class="lin-detail-list">
            ${detailsList.map((ln) => `<li>${fmtInlineMd(ln)}</li>`).join("")}
          </ul>
          ${selNode.git_subject ? `<div class="lin-detail-meta-git">Git 提交：<code>${esc(selNode.short_sha)}</code> · ${esc(selNode.git_subject)}</div>` : ""}
        </details>`
      : `<div class="lin-detail-meta-git">Git 提交：<code>${esc(selNode.short_sha)}</code> · ${esc(selNode.raw_subject)}</div>`;
    detailHtml = `
      <div class="lin-detail-card">
        <div class="lin-detail-head">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong style="font-family:var(--font-mono);font-size:14px;">${esc(selNode.version)}</strong>
            ${kindBadge(selNode.kind)}
            <code class="lin-sha">${esc(selNode.short_sha)}</code>
            <span class="lin-date">${esc(fmtShortTime(selNode.date))}</span>
          </div>
          <div style="display:flex;gap:6px;">
            <button type="button" class="btn btn-ghost" id="btn-lin-expand-ver">在左侧展开该版本</button>
            <button type="button" class="btn btn-primary" id="btn-lin-back-top">返回运行视图</button>
          </div>
        </div>
        <div class="lin-detail-msg">${fmtInlineMd(selNode.title)}</div>
        ${detailsHtml}
        <div class="lin-detail-row"><span class="kv-k">上游父版本</span><div class="lin-chips-wrap">${pLinks}</div></div>
        <div class="lin-detail-row"><span class="kv-k">下游演进</span><div class="lin-chips-wrap">${cLinks}</div></div>
        <div class="lin-detail-row"><span class="kv-k">本版实跑 (${selNode.run_count})</span><div class="lin-chips-wrap">${runChips}</div></div>
        ${resumeHtml}
      </div>
    `;
  }

  lp.innerHTML = `
    <div class="lin-topbar">
      <div>
        <strong style="font-size:13.5px;">版本迭代血缘图</strong>
        <span class="lin-sub">自 Git 标签父子提交真实生成 · 点击任一节点查看上下游与实跑记录</span>
      </div>
      <div style="display:flex;gap:6px;">
        <button type="button" class="btn btn-ghost" id="btn-lin-refresh">刷新</button>
        <button type="button" class="btn btn-ghost" id="btn-lin-close">返回运行视图</button>
      </div>
    </div>
    ${detailHtml}
    <div class="lin-graph-scroll">
      <div class="lin-graph-wrap" style="grid-template-columns:${svgW}px minmax(0,1fr);">
        <svg class="lin-svg" width="${svgW}" height="${svgH}" viewBox="0 0 ${svgW} ${svgH}">
          ${pathsHtml}
          ${dotsHtml}
        </svg>
        <div class="lin-rows">${rowsHtml}</div>
      </div>
    </div>
  `;

  const bindSelectVer = (root) => {
    root.querySelectorAll("[data-lin-ver]").forEach((node) => {
      node.addEventListener("click", () => {
        const v = node.dataset.linVer;
        state.lineageSelectedVer = v;
        state.lineageExpandedFamilies.add(versionFamily(v));
        renderLineageViews();
      });
    });
    root.querySelectorAll("[data-lin-fam-toggle]").forEach((node) => {
      node.addEventListener("click", () => {
        const f = node.dataset.linFamToggle;
        if (state.lineageExpandedFamilies.has(f)) state.lineageExpandedFamilies.delete(f);
        else state.lineageExpandedFamilies.add(f);
        renderLineageViews();
      });
    });
  };
  bindSelectVer(lp);
  bindSelectVer(ll);

  $("btn-lin-expand-all")?.addEventListener("click", () => {
    const allOpen = famOrder.every((f) => state.lineageExpandedFamilies.has(f));
    state.lineageExpandedFamilies = allOpen ? new Set(famOrder.slice(0, 1)) : new Set(famOrder);
    renderLineageViews();
  });

  lp.querySelectorAll("[data-jump-run]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const rid = btn.dataset.jumpRun;
      switchLeftTab("runs");
      await selectRun(rid);
    });
  });
  const chkOnly = $("chk-lin-only-runs");
  if (chkOnly) chkOnly.addEventListener("change", () => {
    state.lineageOnlyWithRuns = chkOnly.checked;
    renderLineageViews();
  });
  const backFn = () => switchLeftTab("runs");
  $("btn-lin-back-left")?.addEventListener("click", backFn);
  $("btn-lin-back-top")?.addEventListener("click", backFn);
  $("btn-lin-close")?.addEventListener("click", backFn);
  $("btn-lin-refresh")?.addEventListener("click", () => loadAndRenderLineage());
  $("btn-lin-expand-ver")?.addEventListener("click", () => {
    if (selVer) {
      for (const r of (state.overview?.runs || [])) {
        if (r.app_version === selVer) {
          const ds = runDatasetKey(r);
          state.expandedDatasets.add(ds);
          state.expandedFamilies.add(`${ds}::${versionFamily(selVer)}`);
          state.expandedVersions.add(`${ds}::${selVer}`);
        }
      }
    }
    switchLeftTab("runs");
    renderLeftRuns();
  });
}

function wireEvents() {
  document.querySelectorAll("[data-left-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchLeftTab(btn.dataset.leftTab));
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
  document.querySelectorAll(".pill-filter[data-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.filter = btn.dataset.filter;
      document.querySelectorAll(".pill-filter[data-filter]").forEach((b) => b.classList.toggle("active", b === btn));
      renderTraceList();
    });
  });
  $("btn-toggle-expand").addEventListener("click", () => {
    if (!state.detail) return;
    const nodes = buildTimelineNodes(state.detail.events || []).filter((n) => n.children && n.children.length);
    const anyCollapsed = nodes.some((n) => !state.expandedGroups.has(n.id));
    if (anyCollapsed) {
      nodes.forEach((n) => state.expandedGroups.add(n.id));
      $("btn-toggle-expand").textContent = "折叠全部子代理";
    } else {
      state.expandedGroups.clear();
      $("btn-toggle-expand").textContent = "展开全部子代理";
    }
    state.filter = "key";
    document.querySelectorAll(".pill-filter[data-filter]").forEach((b) => b.classList.toggle("active", b.dataset.filter === "key"));
    renderTraceList();
  });
  $("btn-run").addEventListener("click", async () => {
    try {
      const prevTop = state.overview?.runs?.[0]?.run_id || "";
      const qid = $("qid-select").value || "Q4";
      const repeat = Math.max(1, Math.min(20, Number($("repeat-input").value || 1)));
      await fetchJSON("/api/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question_id: qid, repeat, ...readRunLimits() }),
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
        body: JSON.stringify({ limit: 11, ...readRunLimits() }),
      });
      await pollUntilStarted(prevTop);
    } catch (err) { alert(err.message); }
  });
  $("btn-stop").addEventListener("click", async () => {
    await fetchJSON("/api/stop", { method: "POST" });
    await loadOverview();
  });
}

function initPaneResizers() {
  const shell = $("main-shell");
  if (!shell) return;
  const DEF_LEFT = 280;
  const DEF_RIGHT = 430;
  const MIN_LEFT = 190;
  const MIN_RIGHT = 280;
  const MIN_CENTER = 300;
  let leftW = Number(localStorage.getItem("dsf_left_w") || DEF_LEFT);
  let rightW = Number(localStorage.getItem("dsf_right_w") || DEF_RIGHT);

  const clampAndApply = () => {
    const total = shell.clientWidth || window.innerWidth;
    leftW = Math.max(MIN_LEFT, Math.min(Math.max(MIN_LEFT, total - MIN_CENTER - rightW - 12), leftW));
    rightW = Math.max(MIN_RIGHT, Math.min(Math.max(MIN_RIGHT, total - MIN_CENTER - leftW - 12), rightW));
    shell.style.setProperty("--left-w", `${Math.round(leftW)}px`);
    shell.style.setProperty("--right-w", `${Math.round(rightW)}px`);
  };
  clampAndApply();
  window.addEventListener("resize", clampAndApply);

  const bind = (el, side) => {
    if (!el) return;
    el.addEventListener("dblclick", () => {
      if (side === "left") { leftW = DEF_LEFT; localStorage.setItem("dsf_left_w", String(DEF_LEFT)); }
      else { rightW = DEF_RIGHT; localStorage.setItem("dsf_right_w", String(DEF_RIGHT)); }
      clampAndApply();
    });
    el.addEventListener("mousedown", (e) => {
      e.preventDefault();
      const startX = e.clientX;
      const startLeft = leftW;
      const startRight = rightW;
      el.classList.add("dragging");
      document.body.classList.add("col-resizing");
      const onMove = (ev) => {
        const dx = ev.clientX - startX;
        const total = shell.clientWidth || window.innerWidth;
        if (side === "left") {
          const maxL = Math.max(MIN_LEFT, total - MIN_CENTER - startRight - 12);
          leftW = Math.max(MIN_LEFT, Math.min(maxL, startLeft + dx));
        } else {
          const maxR = Math.max(MIN_RIGHT, total - MIN_CENTER - startLeft - 12);
          rightW = Math.max(MIN_RIGHT, Math.min(maxR, startRight - dx));
        }
        shell.style.setProperty("--left-w", `${Math.round(leftW)}px`);
        shell.style.setProperty("--right-w", `${Math.round(rightW)}px`);
      };
      const onUp = () => {
        el.classList.remove("dragging");
        document.body.classList.remove("col-resizing");
        localStorage.setItem("dsf_left_w", String(Math.round(leftW)));
        localStorage.setItem("dsf_right_w", String(Math.round(rightW)));
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });
  };
  bind($("resizer-left"), "left");
  bind($("resizer-right"), "right");
}

(async function init() {
  initPaneResizers();
  wireEvents();
  await loadOverview();
  const first = state.overview?.runs?.[0];
  if (first) await selectRun(first.run_id);
  setInterval(loadOverview, 4000);
})();
