# Changelog（版本更新与回退记录）

这里只列开发记录。公开仓库仅含部分历史标签，切换前请先保存本地修改并核对标签是否存在。

```powershell
# 查看所有版本标签与提交历史
git log --oneline --decorate

# 回退到指定稳定版本（例如 v0.1.0）
git checkout v0.1.0
# 或在当前分支上无损撤销某次提交
git revert <commit_sha>
```

---

## v1.0.0 (2026-12-31) — 主线四阶段与外部监督闭环定稿、纯净检索与开源整理

- **内循环取证与交卷机制补强**：
  - `fetch_tool.py`：`_clean_text` 保留行首缩进结构；`_parse_pdf` 对引号短语新增跳过空白页的真实页码级精确匹配统计；
  - `graph.py`：`validate_evidence_chain` 支持 `constraint_id / H# / C_H# / K#` 精确映射，仅硬错误（空/假引用、漏约束）拦截，诚实标注的 `unverified` 放行由终审裁量；同一候选实质驳回 `≥3` 次或问题键重叠 `≥2` 次强制收口 `chain_complete=False`；`FINALIZE_PROMPT` 只要存在候选证据即输出最可能极简短答案。
- **状态机与外部老师通信修复**：
  - `deferred` 假设自动唤醒回 `pending` 时按常规标尺排序，不再覆盖源报错专属的 `retry_priority`；
  - 外部老师判定 `ready_to_finish` 且未触发强制干预时，将 `observed_guidance` 作为只读轻提醒接入 `mentor_block`，减少无效扩搜。
- **纯净检索与基准防泄露过滤**：
  - `tools/search_tool.py` / `tools/search_quota.py`：新增 `LinkupSearcher`（请求 `outputType=searchResults`、默认 `depth=fast`、`snippet <= 800` 字）与 `_is_gaia_leak_url()` 基准泄露过滤，并接入密钥级额度自适应调度（保留 `BrightDataSerpSearcher` 作可选备用）。
- **开源仓库结构与文档体系整理**：
  - 新增 MIT `LICENSE`、`NOTICE`、重写 `README.md` 与 `docs/{01-evolution,02-experiments,03-architecture,04-reproduction}/`，将历史开发记录归档至 `docs/archive/`，并在 `results/v1_benchmarks/` 归档分阶段量化基准数据与全景图表（本地 `runs/` 原始轨迹保持 `.gitignore` 隔离）。

---

## v0.8.19 (2026-12-28) — 硅基流动优先，余额不足时改用 DeepSeek 官方接口

- 统一三种角色和评估的模型入口。可选开启硅基流动优先，保留每个角色的超时、温度、思考设置及工具绑定。明确收到余额不足错误后重试当前模型请求，按密钥指纹记住切换状态。工作台展示当前生效的模型和参考成本。
- 110 项测试通过。硅基流动实测一次工具调用，余额耗尽、并发切换及后续请求沿用官方接口通过模拟响应验证。未实际耗尽余额，未重跑评测集。

## v0.8.18 (2026-12-28) — 全文关键词重排取 Top-8，压缩阈值 8,000 字符

- 在 v0.8.17 的检索调度上恢复全文缓存。取消抓取阶段的 12,000 字符截断和 PDF 60 页上限。对网页、Jina、PDF 的全部正文块按不同命中词数排序，同分取靠前的块，最多选 8 个正分块。每块 800 字符，相邻重叠 120。换查询命中缓存时从全文重新选段。
- 下游压缩阈值从 6,000 调为 8,000 字符。短文、无有效词和零命中仍传全文，学术接口与保底摘要沿用直送路径。只有交给压缩层的正文超过 8,000 字符才触发额外的 Flash 分块重排，沿用最多 20 个候选块的规则。
- 保留搜索源额度调度、网页级重排和缓存配置。104 项离线测试通过，未重跑付费评测。

## v0.8.17 (2026-12-28) — 搜索来源随额度状态调整顺序

- 固定首查组会反复请求已无额度的接口。现将已耗尽的 Exa、Serper、Tavily 密钥移至 DuckDuckGo 之后，其他首查源继续并行。冷却后按需重试，成功后恢复优先级。Exa 和 Tavily 在新月份首次检索时可提前复查。
- 本机记录跨重启保留。测试覆盖同一来源不同密钥、全部耗尽、月初恢复、并发复查和临时限流。月初用模拟时钟验证。

## v0.8.16 (2026-12-28) — 支持 Exa 和 Serper 并行检索

- **检索顺序**　原先强制 DuckDuckGo 首查、Exa 末查，无法让两个来源共同提供候选。设置 `SEARCH_PRIMARY_SOURCES=exa,serper` 后，两者并行查询，按来源交替合并并去重，不足 3 条再查 DuckDuckGo。留空沿用原顺序。
- **额度与降级**　未命中缓存时两个可用接口均会发出请求。一方失败时仍保留另一方结果，Exa 的 402 冷却逻辑不变。
- **验证**　86 项测试通过，覆盖并发、去重、缺少密钥和额度不足。实网单次联合查询中 Serper 返回 5 条，Exa 返回 402，未触发 DuckDuckGo。尚未实测两个来源同时成功。

## v0.8.15 (2026-12-28) — 恢复 v0.8.13 选段，优先 DuckDuckGo，Exa 最后补查

- **正文处理**　恢复 v0.8.13 抓取、选段和缓存方式。普通网页与 Jina 先截至 12,000 字符，再按任务目标和查询词选 Top-3。PDF 恢复最多 60 页，先选段后截断。学术 API 恢复长度上限。下游保留 6,000 字符阈值。旧版本代码默认 Top-4，本次统一为当时实跑的 Top-3。
- **检索顺序**　启用 DuckDuckGo 时先单独查 DDGS，默认后端依次为 DuckDuckGo、Yahoo、Brave，首个有可用链接的后端返回。去重后不足 3 条才按顺序补查配置有效的其余来源，最后是 Exa。排除 DDGS 的相对链接，修复首条结果重复时漏掉后续链接的问题。
- **额度保护**　Exa 返回 HTTP 402 后，同一进程内相同密钥暂停请求 1 小时。跳过时标为 `exa_quota_paused`。可选的博查、阿里云 IQS 不再请求生成摘要或额外重排分数。
- **验证**　79 项测试通过。实网抽查确认 DuckDuckGo 排第一，遇到验证页和限流时免费搜索仍可能无结果。未发起付费调用，未重跑 GAIA。

---

## v0.8.14 (2026-12-28) — 全文缓存与关键词 Top-6 选段，压缩阈值保留 6,000 字符

- **抓取**　取消网页、Jina 和学术 API 的本地 12,000 字符上限，PDF 解析全部可提取文字的页面，保留页码。移除 `FETCH_MAX_CHARS`。默认不再向 Jina 指定 50,000 token 上限，仍支持显式设置 `JINA_TOKEN_BUDGET`。全文范围以来源实际返回和解析成功的内容为准。
- **选段**　网页、Jina 和 PDF 按本次任务目标与查询词对全文逐块打分。每块 800 字符，相邻重叠 120，按不同命中词数降序，同分优先靠前的块。默认 `FETCH_QUERY_TOPK=6`，只选正分块。总共不超过 6 块、没有有效词或全部零分时传递全文。学术 API 和保底摘要继续直送压缩层。
- **缓存与日志**　同一次运行的 URL 缓存保留清洗后的完整正文。命中缓存时重新选段，再按网址、任务目标、质量和选段内容复用压缩结果。原有网址去重规则不变。`fetch_compress` 新增 `source_chars` 和 `input_chars`，分别记录选段前和送入压缩层的字符数。
- **压缩**　保留 `COMPRESS_MAX_DOC_CHARS=6000`。按默认参数选出的 6 块拼接后最多 4,805 字符。只有传入的正文超过 6,000 字符才额外调用 Flash 分块重排。网页重排和证据提取流程保持原样。
- **验证**　`pytest -q` 79 项通过。使用 G9、G45、G23 的历史任务目标和查询词复查 3 份公开资料，4 次选段长度与之前的 Top-6 对照记录一致。未重跑付费模型或 63 题评测。

---

## v0.8.13 (2026-12-27) — 严格零损失提效 4 项（`#1` 系统消息前缀 / `#2` 压缩缓存 / `#5` 连接池 / `#6` 批跑受控并发）

- **`#1` 静态规则升为 `SystemMessage`（收尾 KV Prefix Cache）**（`tools/compress.py`、`tools/rerank.py`、`subagents.py`）：拆分 `COMPRESS_SYSTEM`/`USER`、`CHUNK_RERANK_SYSTEM`/`USER`、`RERANK_SYSTEM`/`USER` 与 `HYPOTHESIS_VERIFY_SYSTEM`/`USER`（修复原 `HYPOTHESIS_VERIFY_PROMPT` 将 `VERIFY_CORE_RULES` 埋在 `{evidence_json}` 后的前缀失效问题），保留旧 `*_PROMPT` 兼容别名。
- **`#2` 单题内 `compress_cache` 零损去重**（`graph.py`、`subagents.py`）：按 `(normalized_url, normalized_objective, quality|sha1[:16])` 缓存 `CompressedEvidence`，同页同目标免重复 Flash 压缩；换目标或文档升级自动重压；命中仍完整注册 `[C#]` 与 `dead_urls`，并记录 `compressed_from_cache` 标记。
- **`#5` `httpx.AsyncClient` 单次运行连接池复用**（`tools/fetch_tool.py`、`runner.py`）：为 `SimpleFetcher` / `JinaReaderFetcher` / `HybridFetcher` 新增 `open_session()` / `close_session()`，由 `execute_run()` 生命周期托管并在 `finally:` 释放（独立调用保留 fallback）。
- **`#6` `BatchManager` 批跑受控并发**（`runner.py`、`web/server.py`）：`EvalRequest` 与 `BatchManager.start_jobs()` 支持 `concurrency`（`1..4`，默认 `1`），以 `asyncio.Semaphore` 并发执行多题（每题隔离 `workspace` / `cache` / `doc_fetcher`），兼容 `/api/stop` 取消。
- **报表增强**（`scripts/eval_report.py`、`tests/test_eval_report.py`）：汇总表新增 `KV Cache` 宏均 / 微均 / 均命中 Token 行，并将原 `缓存` 更名为 `url_cache` 以区分。
- **测试与验证**（`tests/test_v0813_lossless_perf.py`、`tests/test_search_rerank_skills.py`、`tests/test_server_api.py`）：适配 `[SystemMessage, HumanMessage]` 与 `concurrency` 参数，全量 `70 passed`（`4.39s`）。

---

## v0.8.12 (2026-12-27) — 零损 KV Cache / Prefix Cache 字节排布优化（`PC-1 ~ PC-4`）

- **`Lead` 主控动静分离**（`deepsearch_flow/graph.py`）：冻结 `SystemMessage`（静态规则 + `skill_index` + `hard_constraints` + `entities/target_ref` + 语种提醒）；新增 `LEAD_DYNAMIC_TEMPLATE`，以不入存档的末尾临时 `HumanMessage` 注入实时账本、`rejected_clues`、`summary_text`、`known_aliases`、`citation_index[-28:]` 与 `mentor_block`（不插第 2 条 `SystemMessage`）。JSON 序列化启用 `sort_keys=True` 保证确定性前缀。
- **工具提示词“稳前动后”**（`deepsearch_flow/tools/compress.py`、`deepsearch_flow/tools/rerank.py`）：重排 `COMPRESS_PROMPT`、`CHUNK_RERANK_PROMPT` 与 `RERANK_PROMPT`，固定规则与 JSON 模板前置，`{question}` 次之，动态任务/查询/正文/候选沉底。
- **子代理跨隔间前缀共享**（`deepsearch_flow/subagents.py`）：`context_lines` 将同题恒定项（原始问题、硬约束、实体槽位/回指、语种提醒）前移至动态项与 `当前子任务` 之前，并开启 `sort_keys=True`。
- **测试与验证**（`tests/test_v0812_kv_cache_layout.py`、`tests/test_subagents_and_graph.py`）：新增 `PC-1 ~ PC-4` 专项单测，全量 `66 passed`（`3.94s`），占位符审计 `OK`，零泄露复扫 `[]`。暂未触发实网重跑，真实命中率提幅待后续实测。

---

## v0.8.11 (2026-12-27) — 5 层主流指标体系 + `cache_read_tokens` + 右侧 Trace UI 仪表盘替换

- **精确缓存计价字段**（`config.py`、`schemas.py`）：`extract_token_usage` 与 `TokenTotals` 新增 `cache_read_tokens`（兼容 `input_token_details.cache_read` 与 `prompt_cache_hit_tokens`）。
- **共用指标模块与离线报表**（`deepsearch_flow/metrics.py`、`scripts/eval_report.py`）：支持 5 层主流指标（`EM`、`RAGAS Context Recall` / `Context Precision (AP)` / `F1`、`RAGAS Faithfulness`、`Correct Stopping Behavior` / `Utility & Compactness`、`延迟` / `成本`）数据集均值汇总；Judge 输出逐条布尔数组由 Python 精确计数并缓存至 `workspace/eval_metrics.json`。
- **Trace 工作台右侧面板升级**（`web/server.py`、`web/static/app.js`、`web/static/styles.css`）：`GET /api/runs/{run_id}` 返回 `metrics`，新增 `POST /api/runs/{run_id}/eval-metrics`；选中 `run_end` 时以 5 层可视化指标卡片、诊断分析及逐条缺失/越界明细替换原巨幅 JSON（原始 JSON 收纳至默认折叠 `<details>`）。

---

## v0.8.10 (2026-12-27) — 纯底层提效瘦身（零改 Prompt）：Run 级网页缓存 + 空壳直降级/跳过 + 查询查重与回执瘦身

- **① Run 级 `url_cache`**（`graph.py`、`subagents.py`）：单题专属内存字典（代码托管、仅允许低质→高质升级）。已抓全文 0ms 复用（换目标可重新提取），已撞付费墙/失败页跳过重复 HTTP 与重复 Flash 压缩（仅当摘要显著更长才重抓）。
- **② 空壳页止损与重排保底收紧**（`subagents.py`、`tools/rerank.py`）：`empty_body / short_shell` 绝不送入 Flash 白压缩（有足够摘要则转 `snippet_only` 保底，无摘要则跳过并缓存）；`rerank` 第 1 名保底收紧为 `score >= 4.0`，剔除 `0~3` 分纯噪音。
- **③ 规范化查询查重与回执瘦身**（`graph.py`、`subagents.py`）：新增 `_query_semantic_key`（仅去引号/标点/`AND`/`OR` 并排序，保留 `paper` 等实义词），跨子代理查重命中直接提示换词且不扣工具额度（单隔间防死循环上限 2 次）；精简子代理工具回执（去掉正常态 `elapsed_ms` / `source_counts` / `empty_reason="ok"`，Trace 日志完整保留）。

---

## v0.8.9 (2026-12-27) — 选项 A：分角色限流 + `open_issues` `superseded_by` 取代 + 收敛期点杀指引

- **分角色搜索与并发限流（零加预算）**（`config.py`、`middlewares.py`、`subagents.py`、`graph.py`）：`explorer` 默认单次上限 **`5`**（`MAX_SEARCHES_PER_EXPLORER`，受 `max_searches_per_subagent` 约束），`verifier` 保持 **`8`**；单轮默认最多派 **`1` 个 `explorer`**（`MAX_EXPLORERS_PER_ROUND`），避免并发 `2×explorer×8=18t` 一回合吞光预算；`LEAD_SYSTEM` 极简补写“探索期宽搜、强候选收敛期优先 `verifier` 点杀”。
- **过期缺口平滑取代（不新增记录本）**（`mentor.py`、`graph.py`）：`resolved_issues` 支持 `"superseded_by"`（仅当替换项确在 `open_issues`/`active` 中时生效，防偷删；历史原文保留在 `mentor_reviews`），且纯措辞取代不误清零 `streak`。

---

## v0.8.8 (2026-12-27) — 修复 `submit_answer` 契约与假打回 + 收窄 `open_issues` 与短答案收敛

- **强类型交卷表头 + 门禁别名兼容**（`graph.py`）：`submit_answer_schema_tool` 的 `constraint_checklist` 改为 `list[ConstraintCheck]`；`validate_evidence_chain` 兼容 `satisfied` / `citation_ids`（取首个已登记有效引用）/ `detail` / `note`（证据真实性门禁一分不松），并在退回消息中附 `format_example`；减少 `Q1–Q11` 与 `G1–G5` 中 `36/37` 次假拦截（零扩写 `LEAD_SYSTEM`）。
- **收窄 `open_issues` + 去重微调**（`mentor.py`）：`RULES` 仅增 4 字改为 `open_issues 只列影响答案对错的事实缺口`（不加新记录本、不写“严禁”补丁），并轻微收紧 `_issue_key` / `_is_dup_issue` 抑制同义缺口堆积。
- **极简短答案收敛**（`graph.py`）：`MENTOR_ALIGN_PROMPT` 与 `FINALIZE_PROMPT` 明确不唯一时 `final_answer` 仅放最可能极简主答案、说明放 `rationale`；保持 `max_searches_per_subagent=8` 作受控对照。

---

## v0.8.7 (2026-12-27) — 数据集文件夹三级分层 + 支持自定义盲测集 `POST /api/eval`

- **盲测抽样数据集支持**（`runner.py`、`web/server.py`、`data/blind_10_20261227.jsonl`）：`execute_run()` / `BatchManager` 支持透传 `extra` 元数据；`EvalRequest` 新增可选 `dataset`（严格校验 `[A-Za-z0-9_-]+` 防路径穿越，保留题号如 `B1..B10` 并写入 `extra.dataset`）。已从 `question (2).jsonl` 剔除与验证集重合的第 17 题（`Q11`），固定种子 `20261227` 分层抽样 `10` 道未见题（`ZH=5`：`B1–B5`，`EN=5`：`B6–B10`）。
- **左侧三级文件夹分层**（`web/static/app.js`、`web/static/styles.css`）：顶层按数据集文件夹分组（`盲测抽样 · <dataset>` / `验证集 · Q1–Q11`），内层保留 `v0.x → v0.x.y`，组内自然题号升序（支持 `Q1..Q11` 与 `B1..B10`），同题按时间倒序；新文件夹出现时自动展开，其余手动状态跨轮询保留。

---

## v0.8.6 (2026-12-27) — 左侧运行列表按自然题号排序 + 自动删除中断记录

- **左侧自然题号排序**（`web/static/app.js`）：版本组内改为按 `Q1 → Q2 → … → Q10 → Q11` 升序排列（非 `Q#` 排后），同题号按时间倒序。
- **自动删除中断记录**（`web/server.py`）：服务启动时自动删除 `interrupted` 与孤儿 `running` 目录（兼容 Windows 只读 `uploads/question.txt`），跳过被 `parent_run_id` 引用的血缘父节点，保留用户手动 `stopped`。

---

## v0.8.5 (2026-12-27) — 显式检测 `content_filter` + `task(verifier)` 部分落口自动拆分对齐

- **显式 `finish_reason == "content_filter"` 检测**（`config.py`、`graph.py`、`subagents.py`、`runner.py`、`evaluator.py`）：新增 `ContentFilterError` 与 `is_content_filtered()`，不做任何审核绕过。`brief_plan` / `lead_agent` / `finalize` 命中时立即以 `status="failed"`、`failure_category="content_filter"` 诚实落盘并记录真实 Token（杜绝 HTTP 200 空返回假标 `completed` 或盲目重试）；`_ask_mentor` 抛异常阻止伪放行；`run_subagent` 返回 `status="error"` / `error="CONTENT_FILTERED"`；`verify_hypothesis_item` 标记 `source_errors["content_filter"]`。
- **`task(agent_type="verifier")` 部分落口自动拆分对齐**（`graph.py`）：保留 `run_subagent` 返回的 `extra_meta`；当 `verifier` 子代理判 `insufficient` 且同时给出 `confirmed_subclaim`、`remaining_subclaim` 与有效 `[C#]` 时，复用既有去重逻辑将已证实半句升级/登记为 `verified`，未证实半句拆为 `deferred` 子项并触发 `hypothesis_split` 事件（与 `verify_hypothesis` 行为一致）。

---

## v0.8.4 (2026-12-27) — 全量 Prompt 与 Skills 7 批体系化瘦身（统一 `VERIFY_CORE_RULES` + 命名对齐）

- **全量瘦身与去重**（`graph.py`、`mentor.py`、`subagents.py`、`tools/rerank.py`、`skills/*/SKILL.md`）：逐批经用户审阅完成 `MENTOR_ALIGN_PROMPT`、`VERIFIER_SYSTEM`+`HYPOTHESIS_VERIFY_PROMPT`（新增共用常量 `VERIFY_CORE_RULES`）、`SHARED_RUBRIC_RULES`+`BRIEF_PROMPT`、`LEAD_SYSTEM`、`MENTOR_WATCH_PROMPT`+`DIAGNOSE_PROMPT`+`RULES`、两份 `SKILL.md`、`EXPLORER_SYSTEM`+`FINALIZE_PROMPT`+`RERANK_PROMPT` 共 7 组精简重构；统一状态命名 `supported/rejected/insufficient`，修正 `VERIFIER_SYSTEM`/`EXPLORER_SYSTEM` 冗余双大括号，补充 `RULES` 整数类型提示与 `deep_search` 同义词扩展指引。

---

## v0.8.3 (2026-12-27) — 显式数值/年份间隔算式核对规则

- **通用算式验算**（`mentor.py`、`graph.py`）：在 `MENTOR_WATCH_PROMPT` 与 `MENTOR_ALIGN_PROMPT` 明确要求遇数值或年份间隔约束时显式写出 `A + Δ = B` 算式核对，算式不成立直接判 `fact_conflict` / `aligned: false`（全通用、零单题暗示）。

---

## v0.8.2 (2026-12-27) — 修复 `brief_plan` 静默空跑与 `replace/merge` 旧表述重复入账

- **`brief_plan` 重试与保底**（`graph.py`）：若 `hard_constraints` 解析为空，自动带格式纠正提示重试 1 次；仍为空则以 `[question]` 保底并标 `warn`，杜绝 `0 条铁律 / 0 条待验猜测` 静默空跑假 `completed`（`v0.8.1` `Q11` 根因）。
- **历史旧表述去重拦截**（`ledger.py`）：`register_hypothesis()` 同步校验 `history`（`revision_log`）中被 `replace / merge` 改写掉的 `old_claim` 与 `before[*]["claim"]`，防止同一句话被重复提交绕过去重白验一轮（`v0.8.1` `Q7` `H5/H6 → H7/H8` 根因）。

---

## v0.8.1 (2026-12-27) — 修复 `query_lang_counts` 真实查询统计 + 单隔间搜索次数护栏

- **真实查询语种统计**（`schemas.py`、`subagents.py`、`graph.py`）：`SubagentResult` 新增 `executed_queries` 字段记录子代理真实发出的 `web_search / academic_search` 查询；`graph.py` 改为按真实子代理查询与核验查询统计 `query_lang_counts` 与 `facts["queries"]`，修复此前误统计 `Lead` 外层中文 `instruction` 的 Bug。
- **单隔间搜索上限护栏**（`config.py`、`subagents.py`）：`GuardrailConfig` 新增 `max_searches_per_subagent = 8`（支持环境变量 `MAX_SEARCHES_PER_SUBAGENT`），单隔间达上限即停手交回 `Lead / Mentor` 复盘，避免单个 `explorer` 一口气烧掉半场预算。

---

## v0.8.0 (2026-12-27) — 落地 A+B 组 6 项通用升级（实体槽位、主干/旁支、B 类否定标尺、收紧 streak、官方学术 API 与语种平衡）

- **A1 · 拆题保留原语言实体槽位与回指**（`schemas.py`、`graph.py`、`subagents.py`）：`ResearchBrief` 新增 `target_ref` / `entities`（兼容旧断点）；`BRIEF_PROMPT` 禁止把原题多个不同实体词合并译成同一个模糊词，并向下游 `Lead` / 子代理 / `final_align` 透传原语言槽位。
- **A2 · 终审区分「主干桥接 vs 旁支约束」**（`graph.py`）：`MENTOR_ALIGN_PROMPT` 升为严审 5 条，必经桥接缺失禁止轻描淡写为“不影响答案”，独立旁支缺失允许诚实标 `unverified`。
- **A3 · 否定条件验证标尺（B 类 · 严格通用表述）**（`graph.py`、`subagents.py`）：区分“明确排他条件”（需直接反证或核查清单）与“尚无已知证据型条件”（核查“候选 + 属性”定向反查覆盖度，未见阳性报道时注明覆盖边界）。
- **A4 · 收紧停滞计数 `streak` 清零条件**（`mentor.py`）：仍有 `open_issues` 且本轮未关闭/缩小缺口、也无新假设定论时，即使模型自评 `progress` 也保留 `streak` 不假清零。
- **B5 · 合法免费官方学术 API 分层接入**（新增 `tools/academic.py`，接入 `tools/fetch_tool.py`、`subagents.py`）：① `AcademicApiFetcher` 仅按 URL 命中 `pubmed / doi.org / arxiv` 时优先接管（NCBI E-utilities → Europe PMC `fullTextXML`/摘要 → OpenAlex 回退 → arXiv Atom），平时零开销；② 独立按需工具 `academic_search`（Europe PMC + arXiv，不混入默认 `search_batch`）。
- **B6 · 语种平衡配额与观测**（`graph.py`、`subagents.py`、`mentor.py`）：非英文原题在 `Lead` 与子代理注入母语并行检索提醒，并向 Mentor `facts` 注入每轮 `query_lang_counts`。

---

## v0.7.12 (2026-12-27) — 解绑重排摘要截断 + `compress_document` 6000 字直通与超长分块重排

- **保留原始搜索摘要供 `snippet_fallback` 使用**（`tools/rerank.py`、`subagents.py`）：重排打分 Prompt 仍只喂前 `500` 字省 Token，但 `RankedSearchResult.snippet` 不再原地截断为 `[:550]`，改由写入 `rerank` Trace 事件时单独截短展示，杜绝 `403` 降级保底只剩残缺片段。
- **`compress_max_doc_chars` 放宽至 `6,000` 字**（`config.py`、`tools/compress.py`）：中等长度（`≤ 6,000` 字）直接 **1 次**全量压缩提取，零额外调用。
- **超长文档（`> 6,000` 字）改为「分块 → 轻量 Flash 块重排 → 选 Top-K 按原序拼接 → 压缩」**（`tools/compress.py`）：避免旧版 `content[:3200]` 或偏向开头的词频截断丢掉末尾结论；块重排解析失败时自动回退“保留首尾（`[...中段略...]`）”。

---

## v0.7.11 (2026-12-27) — 去除终审指代提示中的题型暗示，登记通用待办

- **终审 Prompt 通用化**（`graph.py`）：将 `MENTOR_ALIGN_PROMPT` 第 1 条中易联想到特定题型的示例（“两篇不同文章或两本不同刊物”）改为通用表述（“若原题出现多个同类或相近实体，须逐一区分，严禁混为一谈”）。全仓 `deepsearch_flow/` 与 `skills/` 排查无其他同类示例。
- **待讨论记录**：记下 `Q1` 第 4 块暴露的两个通用缺口——`brief_plan` 原语言实体槽位/回指保留、`MENTOR_ALIGN_PROMPT` 区分「主干桥接缺口 vs 旁支约束缺口」。

---

## v0.7.10 (2026-12-27) — `fetch` 可观测补齐 + 摘要来源防洗白 + PDF 先选再排后截

- **`fetch` 成功事件补齐**（`subagents.py`）：抓取成功时同步发射 `fetch` 事件（`status="ok"`，含 `fetcher` / `quality` / `chars`），低质壳标 `warn`，使真实抓取成功率与耗时独立可见。
- **证据来源质量标记防“洗白”**（`schemas.py`、`tools/citations.py`、`tools/compress.py`、`subagents.py`、`graph.py`、`mentor.py`）：`CitationRecord` 新增 `fetcher` / `quality` 字段（默认兼容旧断点）；同页同句若后续拿到全文则原地升级质量；`snippet_only` 进入压缩器时注入保守提取提示，下游 `Lead`/`Mentor`/`终审` 提示词统一显式标注 `[仅摘要]`，工具返回 JSON 同步透传 `fetcher` / `quality`。
- **PDF 解析改为「先选再排最后截取」**（`tools/fetch_tool.py`）：上限由 `8` 页扩至 `60` 页并保留 `[第N页]` 标记与元数据标题；先提取全段，再按 `query`（去重词项）切块排序选段，**最后**按 `fetch_max_chars` 截断。

---

## v0.7.9 (2026-12-27) — 拧紧老师「真进展 vs 假进展」标尺

- **明确区分真/假进展**（`mentor.py`）：在 `MENTOR_WATCH_PROMPT` 明确“只有 `open_issues` 实质缩小/关闭或核心候选获得锁定/排除证据才算 `progress`；重复确认已 `verified` 背景约束或未获正文空搜（未搜到 ≠ 有效消元）一律算 `stagnation/missing_evidence`”；向 `facts` 显式注入 `newly_settled_ids` 与 `already_verified_ids`。
- **零增益误判硬护栏**（`mentor.py`）：仍有 `open_issues` 且本轮零新引用、零假设变动、零关闭缺口、零账本修订时，代码自动将误判的 `progress` 修正为 `stagnation/stalled`，防止 `streak` 被假清零而错过“跳出死胡同”诊断。

---

## v0.7.8 (2026-12-27) — 重排硬分类封顶 + 摘要窗口放宽 + 跨隔间死页零成本去重

- **门限对齐与摘要放宽**（`tools/rerank.py`）：放行门限由 `>= 3.0` 对齐至 **`>= 5.0`**（保留第 1 名保底），摘要截断窗口由 `220` 字放宽至 **`500` 字**（落盘 `550` 字）。
- **硬分类与代码强制封顶**（`schemas.py`、`tools/rerank.py`）：`RankedSearchResult` 新增 `page_type` / `coverage` 字段，Prompt 改为“先硬分类再按死刻度打分”，并在代码层强制封顶（`none ≤ 2.0`、`single ≤ 4.0`、`shop/catalog/homepage/ad ≤ 3.0`）。
- **跨隔间同查询无效页去重 + 观测补齐**（`subagents.py`、`graph.py`）：全 Run 维护 `(规范化查询词集合, URL)` 无关页集合 `dead_urls`（仅记录全文核查 `relevant=False` 且非降级摘要的页面），在 **`rerank` 前**零成本跳过（换新查询词仍允许重查）；并在 `rerank` Trace 事件补记 `objective` 与 `skipped_dead`。

---

## v0.7.7 (2026-12-27) — Agent 瘦身与 2 处真实去重 Bug 修复（冻结 Agent 架构前收口）

- **统一猜测写入入口**（`ledger.py`、`graph.py`）：新增 `register_hypothesis()` 作为 Lead 与 Mentor 共用的唯一新增猜测入口，统一做归一化去重、死胡同黑名单拦截、`depends_on` 校验与 ID 分配，避免 Lead 照抄 Mentor 猜测空转一轮的问题。
- **引用去重修复**（`tools/citations.py`）：`CitationRegistry.add()` 改为按归一化 URL（去 `#fragment` 与尾斜杠）+ 归一化引文/同页子串包含（≥30 字）去重，减少同页同句重复发放新 `[C#]` ID。
- **零触发分支瘦身与 Prompt 精简**（`config.py`、`mentor.py`、`graph.py`）：① `HYP_ESCALATE_TO_VERIFIER` 默认改 `false`（近 7 题 0 触发，保留环境变量开关）；② 从老师主 Prompt `RULES` 移出 `rehabilitate` 说明（近 7 题 0 触发）；③ 精简 `LEAD_SYSTEM` / `MENTOR_WATCH_PROMPT` / `DIAGNOSE_PROMPT` / `RULES` 中重复表述，并微调 `dedupe_issues` 支持二元字符包含度去重。

---

## v0.7.6 (2026-12-27) — 血缘图全中文化与详细改动展开 + 单次运行秒数预算透传

- **血缘图中文说明与详情展开**（`runner.py`、`app.js`、`styles.css`）：自动解析 `docs/archive/改进日志.md` 与 `CHANGELOG.md`，将血缘图全部版本节点标题与说明中文化，点击节点即可展开结构化改动详情（问题 / 改动 / 验证）及来源；补齐 `v0.3.0` 与 `v0.7.1` 中文记录。
- **单次运行时间预算覆盖**（`runner.py`、`server.py`）：`RunRequest / EvalRequest / ResumeRequest` 支持按次透传 `max_total_seconds`（不改 `.env`）。

---

## v0.7.5 (2026-12-27) — 缺口跨轮去重 + 账本动态变动可视化 + `MEN` 只显改动/额外动作

- **缺口跨轮去重**（`mentor.py`、`graph.py`）：新增标准化与相似度去重（`dedupe_issues`），减少换引号/微调措辞导致的 `final_align.issues` 重复堆叠，并按标准化键匹配关闭 `resolved_issues`。
- **激活 `merge` 与动态账本可视化**（`mentor.py`、`app.js`）：`MENTOR_WATCH_PROMPT` 显式提醒每轮核查已有 `verified` 项的下架/修正/合并；`✓ 可以确认` 标出 `已修正 / 已合并`，`◷ 待验` 标出 `标疑下架 / 下架搁置`，顶部修订条仅统计实际改动（下架/修正/合并/平反/复核）且不再被 `propose` 淹没。
- **`MEN` 卡片精简**（`graph.py`、`app.js`）：`MEN` 与独立 `ledger_revised` 卡片过滤掉 `propose`（新增待验猜测），仅展示实际改账本动作、纠偏引导、检索建议与问题/拦截。

---

## v0.7.4 (2026-12-27) — 分级审查、关联复核与版本追踪

- 老师逐轮轻审，按需诊断。独立终审追踪未解决的证据缺口，账本记录修订依据和上下游依赖。详见 [改进日志.md](docs/archive/改进日志.md)。
- 工作台按版本系列和具体版本分组，支持查看版本血缘。新任务把版本号写进运行记录。
- 批量复测支持指定题号和顺序，每题使用独立的工具、步数和时间预算。

---

## v0.7.3 (2026-12-27) — 统一选猜与老师指导标尺（Shared Rubric）+ 修复终审 3 漏洞

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **同尺不同视角**（`schemas.py`、`graph.py`、`app.js`）：`Lead` 提出猜想与 `Mentor` 给出方向指导共用同一把显式 3 维标尺（`confidence` 把握度 / `scope_reduction` 消元力 / `verifiability` 可验证性，几何平均得分排序），`HypothesisItem` 新增对应评分字段与 `score_reason`；`Mentor` 输出结构化 `recommended_next`；同一条猜测被 `demote` 累计达 `2` 次自动转 `stale` 防反复拉扯。
- **终审 3 漏洞修复**（`graph.py`）：① `aligned = bool(obj["aligned"]) and not m_issues`（有未解决 `issues` 强制驳回）；② 终审按 `constraint_checklist` / `citation_ids` 精确回取全部引用原文（取消 `[-32:]` 盲审截断）；③ 新增 `target_entity` 指代复述字段，先确认原题代词回指哪一个实体再判对齐。

---

## v0.7.2 (2026-12-26) — 顶部账本升级为三栏同步卡片（确认 / 不符合 / 待验搁置）

- **三栏同步总览**（`web/static/app.js`、`web/static/styles.css`）：将原有双栏扩展为 **`✓ 可以确认` | `✗ 不符合` | `◷ 待验 / 暂放 / 搁置`** 三栏卡片，完整同步展示 `pending`、`deferred`、`stale` 猜测与未核实硬约束；三栏均支持独立 `↓ 跟随末行` 开关、滚动位置记忆与底部拖拽条同步调高。

---

## v0.7.1 (2026-12-26) — 适配 DeepSeek 官方原生推理开关参数

- **问题**：接入 DeepSeek 官方接口时，通用 `enable_thinking` 参数被静默映射为无推理输出模式。
- **改动**（`deepsearch_flow/config.py`）：当 `base_url` 指向 `deepseek.com` 且开启思考模式时，改为发送官方原生 `extra_body={"thinking": {"type": "enabled"}}`。
- **说明**：实测开启深度推理后单步耗时显著偏高（约百秒级），后续日常评测切回同模型隔离旁观的 `deepseek-chat` 配置。

---

## v0.7.0 (2026-12-26) — 外侧独立旁观老师（Mentor）+ 可修订动态证据账本 + 终审答问对齐门禁

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **外侧独立旁观老师**（`deepsearch_flow/graph.py`、`config.py`、`runner.py`）：默认与 `Lead` 使用同一模型权重（支持 `MENTOR_MODEL` / `MENTOR_ENABLE_THINKING` 按需覆盖），**上下文彻底隔离**（仅读取原题、硬约束、动态账本、摘要与近期引用，不碰 `Lead` 试错历史）。
  - 每轮 `Lead` 结束后安静旁观 1 眼；**留有探索空间**：仅在**连续 2 轮**判为 `drifting/stalled` 时才把方向建议注入 `Lead`（第 1 轮仅观察记录、不打断）；
  - 交卷前（`submit_answer` / `finalize`）**100% 必做答问对齐终审**（查实体/类型/格式对应、伪确认、否定约束遗漏、推理跳步），有预算时硬否决退回。
- **可修订动态证据账本**（`graph.py`、`schemas.py`）：新增 `apply_ledger_ops` 受控支持 4 种修订——`merge`（合并保留全 `[C#]`）、`demote`（标疑退回 `pending` 优先重验）、`replace`（凭新 `[C#]` 替换旧结论）、`rehabilitate`（凭新 `[C#]` 从黑名单平反解封），全量记入 `revision_log`。
- **UI 可视化**（`web/static/app.js`、`web/static/styles.css`）：新增青色 **`MEN`** 旁观老师卡片（`在轨 ✓` / `观察 1/2 · 暂不干预` / `介入纠偏 ⚠` / `终审通过/驳回`）与账本修订日志条。

---

## v0.6.9 (2026-12-26) — P0 硬约束 1:1 门禁 + P1 免费源按需兜底 + P2 归一化/语义判分

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **P0 · 防缩水偷渡交卷**（`deepsearch_flow/graph.py`）：`validate_evidence_chain` 新增 `required_constraints` 1:1 校验，强制 `submit_answer` 与 `finalize_answer_node` 原样覆盖每一条只读 `brief.hard_constraints`（杜绝自编短清单绕过 `chain_complete=True`）。
- **P1 · 免费源真兜底**（`deepsearch_flow/tools/search_tool.py`）：`MultiSourceSearcher` 区分主力 API 源（`tavily/exa/serper/iqs/bocha`）与免费兜底源（`duckduckgo/wikipedia`）；主力源去重结果 `>= 3`（可配 `FALLBACK_MIN_RESULTS`）时直接跳过兜底源，减少 98% 无效超时报错并提速；无付费/月免 Key 时自动升格为纯免费模式。
- **P2 · 归一化与语义等效判分**（`deepsearch_flow/evaluator.py`、`schemas.py`、`runner.py`、`web/static/app.js`）：保留严格 `exact_match`，新增 `normalized_match`（去书名号/引号/括号注释）与 `semantic_match`（仅未命中时调 1 次 Flash 判断中英译名/简称等价），UI 显示 `语义匹配 ✓` 徽标。

---

## v0.6.8 (2026-12-26) — 汇总区「跟随末行」开关与自由拖拽调高

- **跟随末行**（`web/static/app.js`、`web/static/styles.css`）：`✓ 已查过 · 可以确认` 与 `✗ 已查过 · 不符合` 吸顶标题栏右上角分别新增 `↓ 跟随末行` 开关按钮，开启后实时流刷新始终保持在最末行；未开启时保留当前滚动位置不跳回顶部。
- **自由拉高**（`web/static/app.js`、`web/static/styles.css`）：双栏汇总区底部新增横向拖拽条（`ns-resize`），支持上下自由拖动高度（`64px ~ 60vh`）并自动记入 `localStorage`。

---

## v0.6.7 (2026-12-26) — 彻底去泄露通用化 + 高把握高消元原则 + UI 完整展示修复

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **清理提示词**。将技能说明、主控与重排器中来自本地题库的示例替换为通用示例。
- **高把握高消元选猜原则**（`deepsearch_flow/graph.py`）：在 `BRIEF_PROMPT` / `LEAD_SYSTEM` 显式强化优先挑选「候选集合最小、最容易枚举、把握最大且减少范围最大」的一端切入与反向突破。
- **UI 显式截断修复**（`web/static/app.js`、`web/static/styles.css`）：新增带 `…` 的 `clip()` 函数减少无提示半截切断；保存未截断 `fullSubline`，点击选中任意节点时就地自动展开完整标题与摘要（不再吞字）。

---

## v0.6.6 (2026-12-26) — B 组阶梯核验：第 3 次无源报错未决自动升档为深度 `verifier`

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **阶梯升级**（`subagents.py`、`config.py`、`.env.example`）：前 2 次猜测核验继续走轻量快查（`lightweight_fast_check`）；**仅当前序无网络/源报错（`not retry_priority`）且进入第 `3/3` 次仍未决时**，自动升档为深度 `verifier` 子代理（`escalated_verifier`，仍不计 `subagent_runs`、不占并发配额）。新增 `HYP_ESCALATE_TO_VERIFIER=true` 开关（设 `false` 可一键切回 A 组纯轻量）。
- **UI 可视化**（`web/static/app.js`）：捕获 `hypothesis_escalated` 事件，运行中卡片明确显示“升档 `verifier` 深查中…”。

---

## v0.6.5 (2026-12-26) — 缓存 SSLContext 减少事件循环冻结 + 跳过匿名 Jina 401 + 摘要保底

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **消灭并发假超时**（`tools/fetch_tool.py`、`tools/search_tool.py`）：缓存复用进程级 `ssl.SSLContext`（`AsyncClient` 初始化从 `2.2~3.0s` 降至 `<1ms`，减少 Windows 上 `14s+` 事件循环冻结）；HTML 解析移入 `asyncio.to_thread`。
- **抓取回退与报错透明化**（`tools/fetch_tool.py`、`subagents.py`）：无 `JINA_API_KEY` 时不再盲撞 `r.jina.ai`（已拦截匿名请求 `40103`）；正文抓取失败时自动保留 Tavily/Exa 搜索摘要作为 `snippet_fallback` 保底证据；`HybridFetcher` 聚合保留全部 fetcher 报错，空 `TimeoutError` 改为明确超时提示。

---

## v0.6.4 (2026-12-26) — 接入 Tavily 与 Exa 免费月度检索源

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **新增免费月度续杯适配器**（`tools/search_tool.py`、`config.py`、`.env.example`）：内置 `TavilySearcher`（默认 `basic` = 1 credit/次，免卡每月 1,000 次）与 `ExaSearcher`（默认 `lite` 模式，免卡每月 $10 ≈ 2,500 次），默认 `SEARCH_SOURCES` 更新为 `serper,iqs,tavily,exa,bocha,duckduckgo`（填入对应 Key 即自动启用）。

---

## v0.6.3 (2026-12-26) — 免费多后端搜索重试 + UI 已确认/不符合总览 + 遗留运行态清理

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **免费搜索稳健性**（`tools/search_tool.py`）：`DuckDuckGoSearcher` 改为显式多后端按序回退（默认 `yahoo → duckduckgo → brave`，可用 `DDGS_BACKENDS` 覆盖）、单源超时封顶 8s、首源瞬时网络/超时错误短退避重试 1 次、结果标明真实后端 `ddgs:<backend>`，全失败时输出逐源明细报错。
- **UI 文案与汇总增强**（`web/static/app.js`、`web/static/styles.css`）：修复运行中 `hyp:` 卡片遗留的 `verifier 运行中…` 文案为“轻量快查中…”；头部新增**已查过 · 可以确认**与**已查过 · 不符合**双栏总览（实时同步 `progress_snapshot`）；新增 `interrupted` 状态徽标。
- **遗留 `running` 自动清理**（`web/server.py`、`schemas.py`）：服务启动 `lifespan` 时把进程已退出的历史 `running` 记录标记为 `interrupted`（保留全部事件与断点）。

---

## v0.6.2 (2026-12-26) — 渐进式原子猜想 + 切回轻量快查

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **渐进原子化**（`graph.py`）：强制 `hypotheses` 与 `add_hypothesis` 每次只提出单一最小原子事实，严禁打包多跳链。
- **轻量快查**（`subagents.py`）：`verify_hypothesis_item` 切回单次 `execute_search_pipeline` + 1 次 `flash` 裁决（快且省预算），完整保留 2+1 节拍、`avoid_scope`、严格反证门禁、3 次 `stale`、部分落口 `deferred` 唤起与 `rejected_clues`。

---

## v0.6.1 (2026-12-26) — 复合猜测部分证实落口与 `deferred` 自动唤起

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **部分落口**（`schemas.py`、`subagents.py`、`graph.py`、`app.js`）：复合猜测中已有有效 `[C#]` 的 `confirmed_subclaim` 直接落口为 `verified`；未证实的 `remaining_subclaim` 拆出为 `deferred`（暂放待唤 ≠ 证伪），后续新证据/别名/候选命中 ≥2 个关键词时自动唤回 `pending` 优先重试。

---

## v0.6.0 (2026-12-26) — 2+1 信息增益节拍、`verifier` 深度核验猜测与运行中实时约束进度条

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **2+1 节拍**（`graph.py`、`subagents.py`）：每轮最多选取 **2 条最可能且最不重合** 的待验猜测，底层由深度 **`verifier` 子代理** 核验（仍不计入 `subagent_runs`、不占 `SubagentLimit` 并发上限）；同批独立 `explorer` 自动注入本轮猜测作 **`avoid_scope`（临时避让范围）** 专攻盲区。
- **运行中实时进度条**（`graph.py`、`app.js`）：每轮发射 `progress_snapshot` SSE 事件，UI 运行中实时点亮硬约束条、猜测状态条和实时指标；`HYP` 节点支持点击展开查看内部 `verifier` 检索明细。

---

## v0.5.0 (2026-12-26) — 严格反证删除门槛、改写建议、3 次搁置与死胡同黑名单

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **`discarded` 硬门槛**（`subagents.py`、`schemas.py`）：必须同时具备 `conflict_confirmed=True` 与有效反证 `[C#]`，否则拦截维持 `pending` 并输出 `rewrite_queries`（1～2 条改写/扩展查询）；每条猜测最多尝试 **3 次**，满 3 次未决转 `stale`（搁置 ≠ 证伪）。
- **防遗忘重试 + 死胡同共享清单**（`graph.py`、`subagents.py`、`app.js`）：搜索源报错导致的 `pending` 自动标 `retry_priority=True` 置顶提示 Lead；所有确凿冲突方向写入全局 `rejected_clues` 并注入全部子代理避免重复搜索。

---

## v0.4.1 (2026-12-26) — UI 手动调整最大调用轮次与工具上限

- 顶部增加 `轮次`（`max_total_steps`）与 `工具`（`max_total_tool_calls`）输入框，仅对当次运行/验收/续跑生效。

---

## v0.4.0 (2026-12-26) — 取消质疑机制，改用轻量猜测核验（不计子代理上限）

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **移除**：`BriefDraft`、`propose/commit/discard_brief_draft` 与 `premise_conflict`（回归 3 态：`supported / rejected / insufficient`）。
- **新增**（`schemas.py`、`subagents.py`、`graph.py`、`app.js`）：方案 B 硬约束/猜测分离——`hard_constraints` 只读忠实原题，`hypotheses` 默认 `pending`；提供轻量 `verify_hypothesis` / `add_hypothesis` 工具，**不占 `SubagentLimit` 并发配额、不计入 `subagent_runs`**，Trace UI 独立以 `HYP` 节点与状态条展示。

---

## v0.3.1 (2026-12-26) — 保留“解耦未证实前提”（双向独立枚举再对撞）

- 版本索引见 [改进日志.md](docs/archive/改进日志.md)。
- **保留改动**（`graph.py`、`subagents.py`）：派活与检索时只传本端已证实硬约束，不把另一端尚未闭环的猜测词绑死在查询里；其余预算（`max_total_tool_calls=45`）与控制逻辑维持 `v0.2.0` 原样。

---

## v0.3.0 (2026-12-26) — 子代理搜索配额、停滞切换提示与解耦前提（实验版）

- **改动**：尝试加入子代理单轮搜索配额限制、停滞切换提示，并引入“解耦未证实前提”（两端分别按硬约束独立枚举后再对撞）。
- **结论**：经复盘后发现配额与停滞硬提示过早限制探索空间，遂在 `v0.3.1` 中回退前两项，仅保留“解耦未证实前提”。

---

## v0.2.0 (2026-12-26) — 事务式临时简报副本、证据链门禁与可折叠主线 UI

### 核心升级（不新增模块，在原有模块内演进）
1. **事务式临时简报副本（Copy-on-Write）**（`deepsearch_flow/graph.py`、`schemas.py`、`subagents.py`）
   - 仅在**多次尝试（≥2 次子代理执行）或出现冲突（`premise_conflict` / 失败）**后才放行 `propose_brief_draft`，支持同时针对多个可疑点创建临时副本（`D1`, `D2`...），不污染主简报；
   - 子代理通过 `task(..., draft_id=...)` 沿临时副本查证，拿到有效引用 `[C#]` 后通过 `commit_brief_draft` 写回主简报（`version + 1`），逐步推进；未证出则 `discard_brief_draft` 丢弃。
2. **`verifier` 通用反向核验与前提质疑**（`deepsearch_flow/subagents.py`、`skills/verify_entity/SKILL.md`）
   - 已有候选满足多项强约束时，优先派 `verifier` 假设候选为真反向逐条核对硬约束；裁决扩展为 4 态：`supported / rejected / insufficient / premise_conflict`。
3. **代码级「证据链完备性门禁」**（`deepsearch_flow/graph.py`、`runner.py`、`workspace.py`）
   - `submit_answer` 强制校验 `constraint_checklist` 全部 `verified` 且引用 ID 真实存在；预算有余时缺链直接拒收退回；预算耗尽收口时严禁硬凑，诚实标记 `chain_complete=False` 并列出断链缺口。
4. **Trace 工作台关键节点主线 + 点击向下展开**（`web/static/index.html`、`styles.css`、`app.js`）
   - 中栏默认将 100+ 底层事件收敛为关键主线节点（简报、Lead 决策、子代理折叠卡片、简报副本/写回、护栏拦截、最终结论与硬约束核对条）；点击子代理卡片 `▸ / ▾` 即可向下展开内部搜索/重排/抓取明细。
5. **基础缺陷修复**
   - 修复子代理跑满 `max_turns` 时因末轮仍在调工具导致空总结被标 `no_evidence` 的 Bug（追加无工具强制总结回合）；
   - 默认 `SEARCH_SOURCES` 移除全程 403 的 `wikipedia`；
   - 修复多源并发检索共享 `self.last_error` 导致报错串味的竞态 Bug（改为返回局部 `(results, error)`）。

---

## v0.1.0 (2026-12-26) — 初始瘦身版基线（Tag: `v0.1.0`）

- 完成 LangGraph 混合调度骨架（`brief_plan → lead_agent ⇄ lead_tools → finalize_answer`）、`explorer` / `verifier` 两类子代理、`DanglingToolCall` / `SubagentLimit` / `Summarization` / `BudgetGuard` 四道护栏、本地三抽屉工作区、渐进式 `SKILL.md`、快模型 snippet 重排、可核验引用与极简三栏 Trace 工作台。
