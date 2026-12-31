# `scripts/` 工具脚本说明

| 脚本 | 用途 |
| :--- | :--- |
| `eval_report.py` | 离线汇总评测运行目录的 5 层主流指标（`EM`、`Context Recall / Precision / F1`、`Faithfulness`、`Stopping / Compactness`）、`KV Cache` 命中率、`url_cache` 复用与成本报表 |

```powershell
# 示例：汇总本地 runs/ 目录下的评测指标
.venv\Scripts\python.exe -X utf8 -m scripts.eval_report
```
