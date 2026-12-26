# DeepSearch_Flow

融合 **DeerFlow 2.2 瘦身版核心架构** 与 **DeepSearch 多跳检索专精优化** 的全新独立框架（保留原 `DeepSearch_Agent` 原封不动作为对照基线）。

## 核心架构（总 → 分）

```text
轻量研究简报 (brief_plan)
   ↓
Lead Agent（主模型 + 4 道洋葱中间件） ⇄ task() 动态并发派活（上限 3）
   ├── explorer 子代理（宽搜、挖候选、保留实证别名）
   └── verifier 子代理（单候选独立核验、反证检查、反向别名验证）
   ↓
综合短答案 + 可核验引用矩阵（outputs/answer.json, citations.json）
```

### 4 道硬护栏中间件（`deepsearch_flow/middlewares.py`）
1. `DanglingToolCall`：发请求前自动补占位回执，防 HTTP 400。
2. `SubagentLimit`：并发 ≤3 硬截断 + 物理拔掉子代理 `task()` 防套娃 + 单子代理超时隔离（`TIMED_OUT` 保留兄弟成果）。
3. `SummarizationMiddleware`：超阈值把旧历史压入独立 `summary_text`。
4. `BudgetGuard`：单题步数 / 工具调用 / 总耗时熔断。

### 4 项 DeepSearch 专精升级（`deepsearch_flow/tools/`）
1. **`source_errors` 显式透传**：严格区分 `all_sources_failed` / `partial_failure_empty` / `no_results`。
2. **抓取前快模型 snippet 重排**：保留每条 `score` / `reason` / `kept` 过滤同名噪音页。
3. **实证别名保留**：压缩器提取并传递有原文支撑的别名与译名。
4. **可核验引用注册表**：统一分配 `[C1]`, `[C2]...` 绑定真实 URL 与短引句。

### 本地三抽屉工作区（`runs/<run_id>/`）
- `uploads/`（只读）：输入原件 `question.txt`
- `workspace/`：搜索快照缓存（`search_snapshots/`）、分层 JSON 断点（`checkpoints/`）、子代理隔间日志（`subagents/`）、实时轨迹（`trace.jsonl`）
- `outputs/`：`answer.json`、`answer.md`、`citations.json`

## 运行方式

```powershell
# 启动极简三栏 Trace 工作台（默认 http://127.0.0.1:18780）
.venv\Scripts\python.exe -m deepsearch_flow.cli ui

# 单题运行 / 连续重跑
.venv\Scripts\python.exe -m deepsearch_flow.cli run --qid Q4 --repeat 2

# 从断点续跑（新开运行目录，不覆盖原存档）
.venv\Scripts\python.exe -m deepsearch_flow.cli resume --parent <run_id> --step 01_after_brief

# 跑满 11 题基线验收
.venv\Scripts\python.exe -m deepsearch_flow.cli eval --limit 11

# 运行单元测试
.venv\Scripts\python.exe -m pytest -q
```
