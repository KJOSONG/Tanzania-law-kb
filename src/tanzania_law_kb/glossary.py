"""坦桑尼亚法律术语定本词表加载与 Prompt 注入工具。"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

DEFAULT_GLOSSARY_PATH = Path(__file__).resolve().parent / "data" / "glossary_tz_law.json"


@lru_cache(maxsize=4)
def load_glossary(path: Path | None = None) -> list[dict[str, str]]:
    """加载结构化法律术语定本词表。"""
    target = path or DEFAULT_GLOSSARY_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    terms = data.get("terms", [])
    return [dict(item) for item in terms if item.get("en") and item.get("zh")]


def select_relevant_terms(
    text: str,
    domains: tuple[str, ...] | None = None,
    max_terms: int = 60,
    glossary_path: Path | None = None,
) -> list[dict[str, str]]:
    """按原文命中与领域相关性筛选待注入 Prompt 的术语子集（总是保留法律体例基础词）。"""
    all_terms = load_glossary(glossary_path)
    low_text = text.lower()
    selected: list[dict[str, str]] = []
    seen: set[str] = set()

    # 1. 优先收入文本中直接命中关键词或属于法律体例核心词的术语
    for item in all_terms:
        en = item["en"]
        base_en = en.split("(")[0].strip().lower()
        abbr = ""
        if "(" in en and ")" in en:
            abbr = en[en.find("(") + 1 : en.find(")")].strip().lower()
        hit = base_en in low_text or (abbr and abbr in low_text)
        if hit or item.get("domain") == "legal_drafting":
            if en not in seen:
                selected.append(item)
                seen.add(en)

    # 2. 补充指定领域术语
    if domains:
        for item in all_terms:
            if item.get("domain") in domains and item["en"] not in seen:
                selected.append(item)
                seen.add(item["en"])

    # 3. 如仍不足，按原序补齐至 max_terms
    if len(selected) < max_terms:
        for item in all_terms:
            if item["en"] not in seen:
                selected.append(item)
                seen.add(item["en"])
            if len(selected) >= max_terms:
                break

    return selected[:max_terms]


def format_glossary_prompt_block(
    text: str = "",
    domains: tuple[str, ...] | None = None,
    max_terms: int = 60,
    glossary_path: Path | None = None,
) -> str:
    """生成可直接嵌入 Gemini Batch 翻译/质检 Prompt 的术语硬约束文本块。"""
    terms = select_relevant_terms(
        text=text,
        domains=domains,
        max_terms=max_terms,
        glossary_path=glossary_path,
    )
    lines = ["【坦桑尼亚法律术语定本词表（必须严格遵循）】"]
    for t in terms:
        sw = f" | SW: {t['sw']}" if t.get("sw") else ""
        lines.append(f"- {t['en']} => {t['zh']}{sw}")
    return "\n".join(lines)
