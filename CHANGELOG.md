# Changelog（版本更新与回退记录）

本项目采用本地 Git 标签管理每一个重要版本，支持随时一键回退：

```powershell
# 查看所有版本标签与提交历史
git log --oneline --decorate

# 回退到指定稳定版本（例如 v0.1.0）
git checkout v0.1.0
# 或在当前分支上无损撤销某次提交
git revert <commit_sha>
```

---

## v0.3.0 (2026-12-26) — 子代理搜索配额、停滞换思路提示与未证实前提解耦

- 完整复盘记录见 [改进日志.md](改进日志.md)。
- **配额切块**（`config.py`、`subagents.py`）：限制 `explorer` 单隔间最多 `4` 次搜索、`verifier` 最多 `3` 次（总调用预算默认 `55`），撞上限后自动进入无工具强制 JSON 总结。
- **空转停滞优先换思路**（`graph.py`）：按 `brief_version | verified_cids | unique_candidates` 跟踪停滞轮次，连续 ≥2 轮无新突破时注入中性「策略切换提示」（换方向/深挖候选/换词），不强行质疑简报。
- **解耦未证实前提**（`graph.py`、`subagents.py`）：要求双向只按本端已证实约束独立枚举，最后再交叉对撞。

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
