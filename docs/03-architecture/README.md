# 系统架构详解（`deepsearch_flow`）

> 本文面向希望深入代码、复现设计或二次开发的读者，按 **代码模块地图 $\rightarrow$ 内循环四阶段状态流 $\rightarrow$ 外部动态老师与三态账本 DAG $\rightarrow$ 动静分离缓存排布与四道洋葱护栏** 展开。

---

## 1. 代码模块地图

```text
deepsearch_flow/
├── cli.py              # 命令行入口（ui / run / resume / eval）
├── config.py           # 配置加载、ModelSpec / GuardrailConfig / RetrievalConfig、cache_read_tokens 提取
├── schemas.py          # ResearchBrief、HypothesisItem、CitationRecord、TokenTotals 等强类型契约
├── workspace.py        # 单题三抽屉工作区（uploads / workspace / outputs）与断点落盘
├── events.py           # 结构化事件发射器 TraceEmitter（落盘 trace.jsonl 并通过 SSE 推送工作台）
├── middlewares.py      # 4 道洋葱式护栏（悬空回执修复 / 并发与防套娃限流 / 滚动摘要 / 硬预算熔断）
├── graph.py            # 主图编排：问题分解、Lead 动静分离、2+1 快查调度、证据链门禁、终审与收口
├── ledger.py           # 动态三态假设账本 DAG：新增/合并/改写/降级/重检、无环校验与依赖级联复审
├── mentor.py           # 上下文隔离的外部老师：逐轮旁观、问题黑板维护与受控账本纠偏
├── subagents.py        # explorer / verifier 隔间子代理、轻量快查 verify_hypothesis_item、单题缓存复用
├── skills.py           # 渐进式技能目录（常驻轻量卡片，按需 load_skill 展开细则）
├── llm_route.py        # 可选多通道模型路由（余额耗尽按密钥指纹自动无感回退）
├── observations.py     # 被动零侵入遥测上下文与原子 JSON 工具
├── metrics.py          # 5 层主流评估指标计算与缓存（workspace/eval_metrics.json）
├── evaluator.py        # 精确匹配、归一化匹配与语义等价核验
├── runner.py           # execute_run() 生命周期托管（连接池复用、BatchManager 受控并发、版本演进解析）
└── tools/
    ├── search_tool.py   # 多源检索：Linkup fast(纯检索+防泄露) / Serper / Tavily / Exa / DDG / IQS / Bocha / BrightData
    ├── search_quota.py  # 密钥级额度耗尽冷却与跨 UTC 自然月自动复探（.search-quota/）
    ├── fetch_tool.py    # 混合抓取：全局单例 SSLContext、行首缩进保留、PDF 真实页码短语统计、全文关键词 Top-8 选段
    ├── rerank.py        # 网页级与长文分块级重排（静态规则前置至 SystemMessage）
    ├── compress.py      # 无历史并发证据提取与压缩（8,000 字阈值，SystemMessage 稳前动后）
    ├── citations.py     # [C#] 引用注册表与来源真实性校验
    └── academic.py      # arXiv / Europe PMC / PubMed / OpenAlex 学术文献直连抓取
```

---

## 2. 内循环四阶段与外部监督的全局状态流

```mermaid
flowchart TD
    Q["原始问题 (uploads/question.txt)"] --> S1["阶段 1 · 问题分解 generate_brief()\n只读 hard_constraints + 原词槽位 + 初始 hypotheses"]
    S1 --> L["Lead 主控状态机\n(SystemMessage 冻结前缀 + 末尾临时 HumanMessage 动态尾块)"]
    L -->|"≤2 × verify_hypothesis\n(8.1s 轻量快查, 不占并发槽)"| P["阶段 2 & 3 · 检索与全文选段压缩流水线"]
    L -->|"1 × explorer / verifier\n(空白上下文隔间, 物理拔除 task())"| P
    P -->|"MultiSourceSearcher (纯检索+去泄露)\n→ HybridFetcher (url_cache + Top-8 + PDF页统计)\n→ compress_cache + [C#] 登记"| LED["阶段 4 · 动态三态假设账本 (ledger.py)\nverified(含拆分) / rejected_clues / pending & deferred(自动唤醒)"]
    LED --> M["外部优化 ① · 上下文隔离外部老师 (mentor.py)\n独立黑板 open_issues + 动态修订 merge/replace/demote/recheck"]
    M --> L
    L -->|"submit_answer"| G["双闸门交卷\n1. validate_evidence_chain 代码校验\n2. 独立终审 + ≥3 次实质驳回收敛器"]
    G --> OUT["outputs/answer.json, answer.md, citations.json"]
```

---

## 3. 核心架构机制拆解

### 3.1 动态三态假设账本 DAG 与外部老师闭环（`ledger.py` + `mentor.py`）
- **三态流转与防误杀**：
  - `verified`：必须绑定有效 `[C#]`；当证据仅覆盖复合假设的一半时，通过 `hypothesis_split` 将已证实子句落袋为 `verified`，剩余部分拆分为 `deferred`；
  - `discarded` / `rejected_clues`：仅当拿到明确反证 `[C#]` 时才准拉黑，杜绝把“暂时没搜到”误判为“已证伪”；
  - `pending` / `deferred` / `stale`：挂起的 `deferred` 条目在新一轮证据命中至少 2 个核心实体词时自动唤醒回 `pending`；反复降级满 2 次则转为 `stale` 沉底止损。
- **外部动态老师的受控修订**：
  - 外部老师看不到主控的多轮思考自白，只拿到客观事实快照与引用原文，从根源切断确认偏误；
  - 支持 `replace`（凭证/措辞修正）、`demote`（二手或孤证标疑下架）、`merge`（同义假设合并并取引用并集）、`recheck`（黑名单撤销重检）；所有写操作均经过 `_acyclic` 有向无环图校验与 `affected_ids` 下游依赖级联复审，并在 `register_hypothesis` 拦截换皮重复立项。

### 3.2 保护 KV Prefix Cache 的上下文动静分离拓扑（`graph.py` / `subagents.py` / `tools/`）
- **痛点**：动态账本、引用列表和老师黑板每轮都会变化，若直接格式化进 `SystemMessage`，会导致每轮前缀第 1 个块即失效，后续全部历史消息无法命中服务端 Prefix Cache。
- **解法**：
  - **前缀严格不可变**：`Lead` 的 `SystemMessage` 仅包含静态规则、技能索引、只读硬约束、实体槽位与语种提示；
  - **动态状态置尾且不入存档**：实时账本、`rejected_clues`、`summary_text`、`known_aliases`、近 28 条引用索引与 `mentor_block` 在每轮调用前拼成一条临时末尾 `HumanMessage`，调用返回后立即丢弃、不写入 `messages` 历史，且所有 JSON 均开启 `sort_keys=True` 保证字节级确定性；
  - **工具与子代理同步对齐**：`compress / chunk_rerank / rerank / hyp_verify` 全部拆分为固定 `SystemMessage` + 动态 `HumanMessage`；子代理 `context_lines` 将同题恒定项全部前移至动态子任务之前。

### 3.3 四道洋葱式中间件护栏与异步并发通道（`middlewares.py` / `fetch_tool.py` / `runner.py`）
1. **`DanglingToolCallMiddleware`**：发请求前自动扫描并补齐缺失的 `ToolMessage` 占位回执，降低中断续跑时因缺回执而触发的错误风险，如 `HTTP 400`。
2. **`SubagentLimitMiddleware`**：代码硬截断单轮总并发（默认 `3`）与单轮宽搜 `explorer` 数（默认 `1`），并通过 `strip_task_tool` 物理移除子代理的 `task()` 工具防止无限套娃。
3. **`SummarizationMiddleware`**：消息数或字符数超阈值时保留最近原话（不切裂 `AIMessage/ToolMessage` 对），将早期对话压入独立 `summary_text`。
4. **`BudgetGuard` + 并发通道**：严格执行总步数、总工具数、总墙钟秒数熔断；底层全局复用单例 `ssl.SSLContext` 与单次运行 `httpx.AsyncClient` 连接池，减少 Windows 并发握手阻塞。
