# 环境安装、配置与复现指南

> 按本指南可在本地从零启动三栏 Trace 调试工作台、运行全量离线单元测试与自定义多跳研究任务。**仓库不随附任何 API Key、`.search-quota/` 或受限评测集原始题面与答案**。

---

## 1. 环境安装（Python 3.11+）

```powershell
# 1. 创建并激活虚拟环境
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. 安装项目及测试依赖
pip install -e ".[dev]"

# 3. 复制环境变量模板并填入你自己的 API Key
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

---

## 2. 核心环境变量说明（`.env`）

| 变量名 | 推荐配置与说明 |
| :--- | :--- |
| `DASHSCOPE_API_KEY` / `OPENAI_API_KEY` | 主模型接口密钥（支持任意兼容 OpenAI Chat Completions 协议的服务端，如 DeepSeek / DashScope） |
| `DEEPRESEARCH_BASE_URL` | 模型接口地址，如 `https://api.deepseek.com/v1` 或 `https://dashscope.aliyuncs.com/compatible-mode/v1` |
| `DEEPRESEARCH_MODEL` / `FLASH_MODEL` | 主控/监督模型与快模型名称（可设为同一高性价比模型，也可高低搭配） |
| `SEARCH_SOURCES` | 检索源优先级列表，推荐 `linkup,duckduckgo` 或结合自有额度配置 `serper,tavily,exa` |
| `LINKUP_API_KEY` | Linkup 检索密钥 |
| `LINKUP_DEPTH` | **推荐固定为 `fast`**（使用搜索结果接口，服务端内部处理以供应商实现为准） |
| `LINKUP_SNIPPET_MAX_CHARS` | 默认 `800`，限制单条检索摘要长度以避免挤占重排上下文 |
| `JINA_API_KEY` | 可选但强烈推荐：用于动态网页与复杂排版页面的正文提取兜底（实测将 `snippet_only` 死页率从 `33.2%` 压降至 `1.0%`） |
| `FETCH_QUERY_TOPK` / `COMPRESS_MAX_DOC_CHARS` | 默认 `8` / `8000`（整篇全文缓存分块重排取 Top-8 段落，超过 8,000 字才触发二次分块压缩） |
| `MAX_TOTAL_STEPS` / `MAX_TOTAL_TOOL_CALLS` / `MAX_TOTAL_SECONDS` | 单题洋葱预算护栏，默认 `18` 步 / `45` 次工具 / `600` 秒 |

---

## 3. 运行离线单元测试

```powershell
.venv\Scripts\python.exe -m pytest -q
```

离线测试套件覆盖：四道洋葱护栏、KV Cache 动静分离字节排布、整篇全文缓存与关键词 Top-8 选段、PDF 引号短语真实页码统计、行首缩进保留、三态假设账本与外部老师动态修订、密钥级检索额度冷却与跨月复探、Linkup 纯检索与基准防泄露过滤、FastAPI 工作台接口等模块。

---

## 4. 启动三栏 Trace 工作台与运行任务

```powershell
# 1. 启动 FastAPI + SSE 本地三栏可视化工作台（默认 http://127.0.0.1:18780）
.venv\Scripts\python.exe -X utf8 -u -m deepsearch_flow.cli ui

# 2. 命令行直接运行自定义多跳问题
.venv\Scripts\python.exe -X utf8 -u -m deepsearch_flow.cli run --question "你的多跳事实核验问题"

# 3. 从任意历史运行的指定检查点无损分支续跑（不覆盖原运行存档）
.venv\Scripts\python.exe -X utf8 -u -m deepsearch_flow.cli resume --parent "替换为运行ID" --step 02_after_lead_r1

# 4. 离线汇总本地 runs/ 下的 5 层评估指标与 KV 缓存报表
.venv\Scripts\python.exe -X utf8 -m scripts.eval_report
```

> **数据目录说明**：公开仓库在 `data/` 下仅保留自建的 10 题中英双语盲测样例 `blind_10_20261227.jsonl` 供开箱体验；若本地放置了自定义 `data/validation.jsonl`，`load_questions()` 会自动优先加载（已配置 `.gitignore` 防止误提交受限数据集）。

---

## 5. Windows 常见运行排坑

- **终端编码**：在 Windows PowerShell 下建议始终携带 `-X utf8` 启动 Python，避免标准输出或日志发生 GBK 编码报错。
- **只读快照清理**：单题工作区 `uploads/question.txt` 为防篡改默认设为只读属性；Web 工作台自动清理中断目录时已内置 `onexc` 去只读回调，手动脚本删除时请注意先解除只读位。
- **并发抓页握手耗时**：`fetch_tool.py` 已默认复用全局单例 `ssl.SSLContext` 与运行期 `httpx.AsyncClient` 连接池，二次扩展新抓取器时请继续调用 `get_cached_ssl_context()`，避免在 Windows 上同步加载系统证书库阻塞事件循环。
