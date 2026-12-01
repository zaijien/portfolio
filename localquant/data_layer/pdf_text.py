"""PDF 文本抽取。

公告动辄几十页，而关键信息几乎总在前几页。这里做两件事：
  1. 抽取前 N 页文本，超过字符上限则截断；
  2. **把截断事实记录下来**——模型只看到前 3 页和看到全部，结论的可信度完全不同，
     报告里必须写明，否则读者会以为模型读过全文。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pdfplumber


@dataclass
class ExtractedText:
    text: str
    pages_total: int
    pages_used: int
    chars: int
    truncated: bool

    @property
    def coverage(self) -> str:
        if self.pages_used >= self.pages_total:
            return f"全文（{self.pages_total} 页）"
        return f"前 {self.pages_used}/{self.pages_total} 页"


def extract(
    path: Path, *, max_pages: int = 20, max_chars: int = 60000
) -> ExtractedText:
    if not path.exists():
        raise FileNotFoundError(f"找不到原文: {path}")

    parts: list[str] = []
    total = 0
    used = 0
    truncated = False

    with pdfplumber.open(path) as pdf:
        total = len(pdf.pages)
        for index, page in enumerate(pdf.pages):
            if index >= max_pages:
                truncated = True
                break
            used += 1
            chunk = page.extract_text() or ""
            parts.append(chunk)
            if sum(len(p) for p in parts) >= max_chars:
                truncated = True
                break

    text = "\n\n".join(parts)
    if len(text) > max_chars:
        text = text[:max_chars]
        truncated = True

    return ExtractedText(
        text=text,
        pages_total=total,
        pages_used=used,
        chars=len(text),
        truncated=truncated,
    )
