# DeepSearch_Flow

一个用 Python 和 LangGraph 构建的多跳网页研究助手。给它一个需要跨网页核实的问题，可以在本地工作台追踪它查了什么、哪段原文支持了哪个判断，以及它为什么改变方向。

[快速上手](#快速上手) · [架构说明](docs/03-architecture/README.md) · [基准数据与图表](results/README.md)

## 快速上手

在项目根目录使用 PowerShell 和 Python 3.11 或更高版本。离线测试无需密钥。

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
.venv\Scripts\python.exe -m pytest -q
```

启动工作台前，按[配置指南](docs/04-reproduction/README.md)在本地填写模型与搜索服务密钥。实际运行问题可能产生费用。

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
# 编辑 .env 后启动
.venv\Scripts\python.exe -X utf8 -m deepsearch_flow.cli ui
```

打开 [本地工作台](http://127.0.0.1:18780) 提交问题，或直接在命令行运行单题。

```powershell
.venv\Scripts\python.exe -X utf8 -m deepsearch_flow.cli run --question "你要核实的问题"
```

## 为什么要追踪每一步

**找到网页，离拿到证据还有多远？** 一次检索找到了四万多字的版本日志，关键记录却在第 12,000 字之后。旧流程在这里把网页截断了。后续改为先保留全文，再按问题挑选段落，主控才有机会读到那条记录。

## 从问题到证据

| 阶段 | 具体改动 | 历史观测 |
| --- | --- | --- |
| ① 分解问题 | 把题目明说的条件和模型的猜测分开，给容易混淆的实体分别编号 | 正确区分条件与猜测的题数 **15/20 → 19/20** |
| ② 检索与召回 | 合并候选后再重排，分别检查“搜到了吗”和“选中了吗” | 候选召回 **78.8% → 84.7%**，重排后命中 **65.7% → 50.2%** |
| ③ 选段与压缩 | 从整篇正文选取最多 8 段，放宽压缩阈值至 8,000 字符 | 选段保留的事实 **64.1% → 80.2%**，送到主控时 **55.3% → 68.5%** |
| ④ 账本推理 | 记录哪些假设已有证据、哪些被反驳、哪些还要查。先快查单个缺口，必要时再扩大搜索 | 抓页 **1,020 → 625 次**，减少 **38.7%**。预算内完成 **1/20 → 13/20** |

第二步暴露了一个关键问题。候选里已经有有用的网页，重排器却可能因为摘要太短而把整批网页筛掉。只看召回率，就找不到证据丢在哪一步。

## 两项贯穿全程的优化

**让独立导师检查证据。** 主控可能把“只证明了前半句”记成“整条已证实”。没有过程导师时，这条记录可能一直留到终审。只给提醒时，下一轮仍能读到旧判断。允许导师改账本后，下一轮可以直接从待核实的部分接着查。20 题里有 **15 题发生过修订，共 45 次**。导师负责过程纠偏，答案评分另行进行。

**减少重复计算和等待。** 固定规则放在消息开头，变化的账本放到末尾。历史基线 20 次运行与后续 160 次运行的 API 输入缓存命中率分别为 **16.73% 和 32.07%**。独立的 8 页并发压测中，复用 SSL 上下文并移出阻塞解析后，事件循环最长停顿从 **14.1 秒降至 0.153 秒**。

这些数字来自历史配置的过程评估和独立压测。检索源、时限及样本量存在差异，预算内完成也不代表答对。详见[指标定义与比较边界](docs/02-experiments/README.md)。

## 阅读路线

- [设计演进](docs/01-evolution/README.md) · [具体案例](docs/02-experiments/case-studies.md) · [问题复盘](docs/01-evolution/lessons-learned.md)
- [代码与架构](docs/03-architecture/README.md) · [配置与运行](docs/04-reproduction/README.md) · [图表和 CSV](results/README.md) · [历史笔记](docs/archive/)

## 开源协议与致谢

- 开源协议：[MIT License](LICENSE)
- 致谢与数据边界声明：[NOTICE](NOTICE)（致谢 **DeerFlow** 与早期学习基线 **DeepSearch_Agent**）
- 版本更新记录：[CHANGELOG.md](CHANGELOG.md)
