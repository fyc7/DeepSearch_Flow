# -*- coding: utf-8 -*-
"""渐进式 SKILL.md 注册表：启动时只读 YAML 元数据卡片，命中任务时才按需展开全文。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml


@dataclass(frozen=True)
class SkillCard:
    name: str
    description: str
    triggers: list[str]
    path: Path


def _split_frontmatter(text: str) -> tuple[dict, str]:
    m = re.match(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n(.*)$", text, flags=re.DOTALL)
    if not m:
        return {}, text.strip()
    meta = yaml.safe_load(m.group(1)) or {}
    if not isinstance(meta, dict):
        meta = {}
    return meta, m.group(2).strip()


class SkillRegistry:
    """只把轻量目录卡片注入系统提示词；调用 load_skill() 才返回完整操作手册。"""

    def __init__(self, skills_dir: Path):
        self.skills_dir = Path(skills_dir)
        self._cards: dict[str, SkillCard] = {}
        self.reload()

    def reload(self) -> None:
        self._cards.clear()
        if not self.skills_dir.exists():
            return
        for skill_md in sorted(self.skills_dir.glob("*/SKILL.md")):
            raw = skill_md.read_text(encoding="utf-8")
            meta, _ = _split_frontmatter(raw)
            name = str(meta.get("name") or skill_md.parent.name).strip()
            desc = str(meta.get("description") or "").strip()
            triggers = [str(t).strip() for t in (meta.get("triggers") or []) if str(t).strip()]
            self._cards[name] = SkillCard(
                name=name,
                description=desc,
                triggers=triggers,
                path=skill_md,
            )

    def list_cards(self) -> list[SkillCard]:
        return list(self._cards.values())

    def render_index_prompt(self) -> str:
        """生成极简目录卡片（~150 tokens），避免系统提示词臃肿。"""
        if not self._cards:
            return "（当前无扩展技能）"
        lines = ["可用技能目录（仅索引；需要执行对应阶段时调用 load_skill(name) 展开全文）："]
        for c in self._cards.values():
            trig = f" | 触发：{', '.join(c.triggers)}" if c.triggers else ""
            lines.append(f"- `{c.name}`：{c.description}{trig}")
        return "\n".join(lines)

    def load_skill(self, name: str) -> Optional[str]:
        card = self._cards.get((name or "").strip())
        if card is None or not card.path.exists():
            return None
        _, body = _split_frontmatter(card.path.read_text(encoding="utf-8"))
        return f"# Skill: {card.name}\n\n{body}"
