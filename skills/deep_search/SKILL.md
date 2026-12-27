---
name: deep_search
description: 宽搜排障手册：source_errors 排查、跨语种别名与泛词扩展。
triggers:
  - source_errors 或 0 条命中
  - 跨语种/跨地区实体或译名差异
---

1. **报错排查**：`all_sources_failed / partial_failure_empty` 时拆短核心词或换同义词/语言重试（如专业术语 ↔ 通俗表述），不凭空结果淘汰。
2. **双语与别名**：并列尝试原语言正式名、外文原名、简称与常见旧译名；发现同实体多名称时写入 `aliases`。
3. **学术入口**：遇论文、文献或预印本且普通检索不足时，按需切 `academic_search`。
