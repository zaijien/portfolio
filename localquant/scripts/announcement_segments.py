"""Build deterministic PDF evidence references for the H3-003 development pilot."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from io import BytesIO

import pdfplumber

from agents.news_agent import _flat
from scripts.prepare_h3_samples import _announcement_path

MAX_PAGES = 20
MAX_CHARS = 60000


@dataclass(frozen=True)
class Segment:
    id: str
    locator: str
    text: str
    display: str | None = None


def _page_segments(page, number: int):
    tables = page.find_tables()
    if tables:
        def outside_table(obj):
            if obj["object_type"] != "char":
                return True
            x = (obj["x0"] + obj["x1"]) / 2
            y = (obj["top"] + obj["bottom"]) / 2
            return not any(x0 <= x <= x1 and y0 <= y <= y1 for x0, y0, x1, y1 in
                           (table.bbox for table in tables))

        prose = page.filter(outside_table).extract_text() or ""
    else:
        prose = page.extract_text() or ""
    lines = [line.strip() for line in prose.splitlines() if line.strip()]
    for start in range(0, len(lines), 3):
        yield Segment(f"p{number}-x{start // 3 + 1}", f"第 {number} 页正文", "\n".join(lines[start:start + 3]))
    for index, table in enumerate(tables, 1):
        for row_number, row in enumerate(table.extract(), 1):
            cells = [(column, cell.strip()) for column, cell in enumerate(row, 1) if cell and cell.strip()]
            if cells:
                yield Segment(f"p{number}-t{index}-r{row_number}",
                              f"第 {number} 页表 {index} 第 {row_number} 行",
                              "\n".join(cell for _, cell in cells),
                              " | ".join(f"列{column}：{cell}" for column, cell in cells))


def load_segments(sample: dict) -> tuple[list[Segment], str, dict]:
    data = _announcement_path(sample["raw_path"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != sample["pdf_sha256"]:
        raise ValueError("公告 PDF 与样本清单指纹不符")
    segments, rendered = [], []
    used = 0
    with pdfplumber.open(BytesIO(data)) as pdf:
        total_pages = len(pdf.pages)
        for number, page in enumerate(pdf.pages[:MAX_PAGES], 1):
            for segment in _page_segments(page, number):
                if len(_flat(segment.text)) < 8:
                    continue
                record = f"[{segment.id}] {segment.locator}\n{segment.display or segment.text}"
                if used + len(record) + 2 > MAX_CHARS:
                    return _finish(segments, rendered, total_pages, truncated=True)
                used += len(record) + 2
                segments.append(segment)
                rendered.append(record)
    return _finish(segments, rendered, total_pages, truncated=total_pages > MAX_PAGES)


def _finish(segments, rendered, total_pages, *, truncated):
    if not segments:
        raise ValueError("公告没有可引用片段")
    document = "\n\n".join(rendered)
    return segments, document, {
        "segmented_input_sha256": hashlib.sha256(document.encode("utf-8")).hexdigest(),
        "segments": len(segments),
        "table_rows": sum("-t" in segment.id for segment in segments),
        "pages_total": total_pages,
        "segmented_input_truncated": truncated,
    }
