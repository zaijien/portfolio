"""DATA-PROBE-001 报告渲染。

两条纪律：
  1. 所有结论句从实测数据推导，不写死。
  2. 报告必须能承载「坏消息」——数据不可用就写不可用，不修饰。
"""

from __future__ import annotations

import sqlite3
import statistics
import sys
from typing import Any

from store.timeutil import now as _now

TYPE_LABEL: dict[str, str] = {
    "earnings_forecast": "业绩预告",
    "earnings_flash": "业绩快报",
    "periodic_report": "定期报告",
    "major_contract": "重大合同",
    "shareholder_change": "股东增减持",
    "risk_warning": "风险提示",
    "equity_incentive": "股权激励",
    "share_buyback": "股份回购",
    "litigation": "诉讼仲裁",
    "refinancing": "再融资",
    "other": "其他",
}

BOARD_LABEL: dict[str, str] = {
    "sse_main": "沪市主板",
    "szse_main": "深市主板",
    "chinext": "创业板",
    "star": "科创板",
    "bse": "北交所",
    "unknown": "未知",
}


def _pct(part: int, total: int) -> str:
    return f"{part}/{total}（{part / total * 100:.0f}%）" if total else "0/0"


def _dist(counter: dict[str, int], label: dict[str, str] | None = None) -> str:
    if not counter:
        return "无"
    label = label or {}
    items = sorted(counter.items(), key=lambda kv: -kv[1])
    return "、".join(f"{label.get(k, k)} {v}" for k, v in items)


def render(
    *,
    chosen: list[Any],
    entries: list[dict[str, Any]],
    stability: dict[str, Any],
    notes: list[str],
    data_version: str,
    sample_hash: str,
    inserted: int,
    started: Any,
    request_log: list[Any],
) -> str:
    total = len(entries) or len(chosen)

    # ---- 统计 ----------------------------------------------------------
    type_dist: dict[str, int] = {}
    board_dist: dict[str, int] = {}
    month_dist: dict[str, int] = {}
    for e in entries:
        type_dist[e["event_type"]] = type_dist.get(e["event_type"], 0) + 1
        board_dist[e["board"]] = board_dist.get(e["board"], 0) + 1
        month_dist[e["cninfo"]["publish_date"][:7]] = (
            month_dist.get(e["cninfo"]["publish_date"][:7], 0) + 1
        )

    cn_precision = {"minute": 0, "day": 0, "unknown": 0}
    for e in entries:
        cn_precision[e["cninfo"]["precision"]] = cn_precision.get(e["cninfo"]["precision"], 0) + 1

    em_found = [e for e in entries if e["eastmoney"]["found"]]
    em_precision = {"minute": 0, "day": 0, "unknown": 0}
    for e in em_found:
        key = e["eastmoney"]["precision"] or "unknown"
        em_precision[key] = em_precision.get(key, 0) + 1

    pdf_ok = [e for e in entries if e["cninfo"]["pdf"] and e["cninfo"]["pdf"].get("ok")]
    pdf_fail = [e for e in entries if not (e["cninfo"]["pdf"] and e["cninfo"]["pdf"].get("ok"))]
    total_bytes = sum(e["cninfo"]["pdf"]["bytes"] for e in pdf_ok)
    qualities = [e["cninfo"]["quality"] for e in entries if e["cninfo"]["quality"]]
    parse_ok = [q for q in qualities if q["ok"]]
    no_text = [q for q in parse_ok if not q["has_text"]]
    garbled_total = sum(q["garbled"] for q in parse_ok)
    with_tables = [q for q in parse_ok if q["tables"] > 0]
    total_pages = sum(q["pages"] or 0 for q in parse_ok)

    deltas = [e["consistency"]["delta_minutes"] for e in entries
              if e["consistency"]["delta_minutes"] is not None]
    day_gaps = [e["consistency"]["day_gap"] for e in entries
                if e["consistency"]["day_gap"] is not None]
    same_date = [e for e in entries if e["consistency"]["same_date"] is True]

    failed_requests = [r for r in request_log if not r.ok]
    blocked = [r for r in failed_requests if "访问限制" in (r.note or "")]
    elapsed = (_now() - started).total_seconds()

    clock_samples = [e for e in entries if e["cninfo"]["publish_time"]]
    day_only = [e for e in entries if not e["cninfo"]["publish_time"]]

    lines: list[str] = []
    add = lines.append

    add("# DATA-PROBE-001 数据探针报告")
    add("")
    add("> 探针 ID：`probe-001`　数据版本：`" + data_version + "`")
    add(f"> 样本指纹（sample.json SHA-256）：`{sample_hash}`")
    add(f"> 生成时间：{started.isoformat()}")
    add("")
    add("**本报告验证的是「能否拿到可信数据」，不是「策略是否有效」。**")
    add("")

    # 0 -----------------------------------------------------------------
    add("## 0. 首次运行作废说明")
    add("")
    add("本报告是**第二次运行**的结果。首次运行暴露了一个必须记录的数据质量缺陷：")
    add("")
    add("巨潮的 `announcementTime` 在 20 条样本中有 12 条是 `00:00:00`——数据源只有日期，"
        "首次运行的适配器却把它记成 `minute` 精度、置信度 0.9，报告因此错误地声称「全部 minute 精度」。")
    add("")
    add("这不是采集失败，而是适配器把「不知道」伪装成了「知道」，属于本项目最需要防的错误类型。"
        "处理方式：")
    add("")
    add("1. 修正适配器：`00:00:00` 一律降级为 `day` 精度、`publish_time=NULL`；")
    add("2. 新增 `publish_date` 列（永远已知）与可空的 `publish_time` 分离（migration 003）——"
        "否则 day 精度事件会连日期一起丢失，H3 无法开展；")
    add("3. 东财匹配加上**日期门控**：首次运行只用标题相似度，把不同年份的同名公告配成了同一条，"
        "时间差中位数达到 251511 分钟；")
    add("4. 因数据库中尚无任何实验、假设或预测引用这批记录，整库重建而非逐条更正；"
        "**原始 PDF 未被覆盖，仍是同一批文件**。")
    add("")

    # 1 -----------------------------------------------------------------
    add("## 1. 测试环境")
    add("")
    add("| 项 | 值 |")
    add("|---|---|")
    add(f"| Python | {sys.version.split()[0]}（虚拟环境 `.venv`） |")
    add(f"| SQLite | {sqlite3.sqlite_version}（驱动 {sqlite3.version}） |")
    add("| 数据源 | 巨潮资讯网（权威参照）、东方财富（交叉校验） |")
    add("| 抓取策略 | 单域名 1 req/s、不并发、重试 ≤3 次指数退避 |")
    add(f"| 请求总数 | {len(request_log)}（失败 {len(failed_requests)}） |")
    add(f"| 探针耗时 | 约 {elapsed / 60:.1f} 分钟 |")
    add("")

    # 2 -----------------------------------------------------------------
    add("## 2. 样本概况")
    add("")
    add(f"- 样本总数：**{total}** 条（冻结于 `data/snapshots/probe-001/sample.json`）")
    add(f"- 公告类型分布：{_dist(type_dist, TYPE_LABEL)}")
    add(f"- 板块分布：{_dist(board_dist, BOARD_LABEL)}")
    add(f"- 月份分布：{_dist(month_dist)}")
    add(f"- 不同股票数：{len({e['stock_code'] for e in entries})}")
    add("")
    add("### 样本明细")
    add("")
    add("| # | 代码 | 板块 | 类型 | 标题 | 发布日期 | 巨潮时刻 | 精度 | 东财 |")
    add("|---|---|---|---|---|---|---|---|---|")
    for e in entries:
        title = e["title"][:24].replace("|", "／")
        clock = e["cninfo"]["publish_time"][11:16] if e["cninfo"]["publish_time"] else "—"
        em = "✓" if e["eastmoney"]["found"] else "✗"
        add(
            f"| {e['index']} | {e['stock_code']} | {BOARD_LABEL.get(e['board'], e['board'])} | "
            f"{TYPE_LABEL.get(e['event_type'], e['event_type'])} | {title} | "
            f"{e['cninfo']['publish_date']} | {clock} | {e['cninfo']['precision']} | {em} |"
        )
    add("")

    # 3 -----------------------------------------------------------------
    add("## 3. 数据源比较")
    add("")
    add("### 3.1 覆盖率")
    add("")
    add("| 数据源 | 命中 | 说明 |")
    add("|---|---|---|")
    add(f"| 巨潮资讯网 | {_pct(total, total)} | 样本由巨潮选出，100% 是**选择偏差**，不能作为覆盖率证据 |")
    add(f"| 东方财富 | {_pct(len(em_found), total)} | 按个股分页扫描 + **日期门控（±1 天）** + 标题相似度 ≥0.60 |")
    add("")
    if len(em_found) == total:
        add("> 两源本次均 20/20 命中，但这只说明「能对上号」，不说明两源质量相同——"
            "差别体现在时间精度与日期口径上（见 3.2、3.4）。")
    else:
        add(f"> 东财未命中 {total - len(em_found)} 条。可能来自分页深度不足（每只股票最多扫 4 页 × 100 条），"
            "而非数据缺失；下定论前需要更深的扫描。")
    add("")

    add("### 3.2 时间精度")
    add("")
    add("| 数据源 | minute | day | unknown |")
    add("|---|---|---|---|")
    add(f"| 巨潮 | {cn_precision['minute']} | {cn_precision['day']} | {cn_precision['unknown']} |")
    add(f"| 东财 | {em_precision['minute']} | {em_precision['day']} | {em_precision['unknown']} |")
    add("")
    add("> 东财的 `notice_date` 常是「公告日期」（盘后公告会标为次日），`display_time` 才是发布时刻。"
        "本报告优先取 `display_time` 的日期与时刻，避免把两者混用。")
    add("")

    add("### 3.3 文件完整性")
    add("")
    add(f"- 巨潮 PDF 成功获取：{_pct(len(pdf_ok), total)}，合计 {total_bytes / 1024 / 1024:.1f} MB")
    add("- 所有成功文件均通过 `%PDF-` 文件头校验，并计算 SHA-256")
    if pdf_fail:
        add("- 失败明细：" + "；".join(
            f"#{e['index']} {(e['cninfo']['pdf'] or {}).get('error') or '未尝试'}" for e in pdf_fail
        ))
    add("")

    add("### 3.4 时间一致性")
    add("")
    add(f"- 两源都命中的样本：{len(em_found)} 条")
    add(f"- 发布日期完全同日：{len(same_date)} 条")
    if day_gaps:
        gaps = {}
        for g in day_gaps:
            gaps[g] = gaps.get(g, 0) + 1
        add(f"- 日期差分布（东财 − 巨潮，天）：{_dist({str(k): v for k, v in gaps.items()})}")
    if deltas:
        add(f"- 时刻差（东财 − 巨潮）：中位数 {statistics.median(deltas):.1f} 分钟，"
            f"范围 {min(deltas):.1f} ~ {max(deltas):.1f} 分钟，可比 **{len(deltas)}** 条")
    else:
        add("- **时刻差不可比**：两源同时给出「到分钟的时刻」的样本数为 0，因此无法量化时间差")
    add("")
    add("> **重要：这两个时间都不是交易所官方披露时刻。**")
    add("> 巨潮 `announcementTime` 与东财 `display_time` 都是各自平台的收录时间。")
    add("> 本报告测到的只是「portal 与 portal 之间的一致性」，不能当成「信息何时进入市场」的证据。")
    add("")

    add("### 3.5 获取失败率")
    add("")
    add(f"- HTTP 请求失败：{_pct(len(failed_requests), len(request_log))}")
    add(f"- 触发访问限制：{len(blocked)} 次" + ("（**已按边界停止该来源**）" if blocked else ""))
    add("")

    # 4 -----------------------------------------------------------------
    add("## 4. 时间质量")
    add("")
    add(f"- `minute`：{cn_precision['minute']} 条（有到分钟的时刻）")
    add(f"- `day`：{cn_precision['day']} 条（只有日期，`publish_time` 为 NULL）")
    add(f"- `unknown`：{cn_precision['unknown']} 条")
    add("")
    if clock_samples:
        hours = sorted(
            e["cninfo"]["publish_time"][11:16] for e in clock_samples if e["cninfo"]["publish_time"]
        )
        add(f"- 有时刻的样本，时间分布：{hours[0]} ~ {hours[-1]}（共 {len(clock_samples)} 条）")
        evening = sum(1 for h in hours if h >= "15:00")
        add(f"- 其中 **{evening}/{len(clock_samples)} 条在 15:00 之后**发布，即盘后披露")
    add("")
    if day_only:
        add(f"> **{len(day_only)}/{total} 条只有日期。** 这部分事件的最早可执行时点是次日开盘之后，"
            "无法用于任何盘中窗口的策略。这是 ADR-001 决策 2 的直接后果："
            "宁可让样本变少，不可让结论变假。")
    else:
        add("> 全部样本都有到分钟的时刻。但这只说明数据源给了时间戳，"
            "不等于该时间戳就是市场获知信息的时刻。")
    add("")

    # 5 -----------------------------------------------------------------
    add("## 5. PDF 解析质量")
    add("")
    add(f"- 下载成功：{len(pdf_ok)} 条，合计 {total_pages} 页")
    add(f"- 解析成功：{_pct(len(parse_ok), len(pdf_ok))}")
    add(f"- 前 3 页无可提取文本（疑似扫描件）：{len(no_text)} 条")
    add(f"- 乱码字符总数：{garbled_total}")
    add(f"- 首页可识别出表格：{_pct(len(with_tables), len(parse_ok))}")
    if no_text:
        add("- 疑似扫描件：" + "；".join(
            f"#{e['index']} {e['stock_code']}" for e in entries
            if e["cninfo"]["quality"] and e["cninfo"]["quality"]["ok"]
            and not e["cninfo"]["quality"]["has_text"]
        ))
    failed_parse = [e for e in entries if e["cninfo"]["quality"] and not e["cninfo"]["quality"]["ok"]]
    if failed_parse:
        add("- 解析异常：" + "；".join(
            f"#{e['index']} {e['cninfo']['quality']['error']}" for e in failed_parse
        ))
    add("")

    # 6 -----------------------------------------------------------------
    add("## 6. 数据存储")
    add("")
    add(f"- 原始 PDF：`data/raw/announcements/cninfo/` 下 {len(pdf_ok)} 个文件（{total_bytes / 1024 / 1024:.1f} MB）")
    add("- 文件哈希：全部 SHA-256，写入 `event.raw_sha256`")
    add(f"- 元数据：`event` 表新增 **{inserted}** 条记录，含 `publish_date`（必填）与 `publish_time`（可空）")
    add("- 样本清单：`data/snapshots/probe-001/sample.json`")
    add(f"- 数据版本：`{data_version}`（由 sample.json 内容哈希派生，可复现）")
    add("")
    add("> 未入库项：PDF 获取失败的样本、仅用于比较的东财元数据。"
        "`event` 要求 `raw_sha256`，没有原始文件就没有记录——刻意为之，避免出现「无原文的事件」。")
    add("")

    # 7 -----------------------------------------------------------------
    add("## 7. 问题清单")
    add("")
    issues: list[tuple[str, str, str]] = []
    issues.append((
        "巨潮大量记录用 `00:00:00` 表示「只有日期」，与真实时刻不可区分",
        f"{cn_precision['day']}/{total} 条样本" if cn_precision["day"] else "潜在全局",
        "适配器已在入口处识别并降级为 day；任何新数据源都必须做同样处理，否则会静默制造未来函数",
    ))
    if day_only:
        issues.append((
            f"{len(day_only)} 条样本无到分钟的时刻",
            "H3 与所有盘中窗口",
            "这些事件最早只能按次日开盘处理；策略窗口必须据此收缩，不能假设盘中有反应机会",
        ))
    if not deltas:
        issues.append((
            "两源同时具备到分钟时刻的样本为 0，时间差不可量化",
            "时间一致性",
            "需要一个能提供官方披露时刻的来源（交易所披露流水）才能真正校准",
        ))
    if day_gaps:
        off = {g: c for g, c in ((g, day_gaps.count(g)) for g in set(day_gaps)) if g != 0}
        if off:
            issues.append((
                f"两源发布日期存在 1 天错位（{_dist({str(k): v for k, v in off.items()})}）",
                "跨源比对",
                "东财的 notice_date 口径是「公告日期」而非发布日；跨源比对必须以 display_time 为准",
            ))
    if no_text:
        issues.append((
            f"{len(no_text)} 份 PDF 无文本层（疑似扫描件）",
            "解析",
            "需 OCR 或改用公告正文接口，否则 LLM 读不到内容",
        ))
    if blocked:
        issues.append(("抓取过程中触发访问限制", "抓取", "已按边界停止；后续需降低频率或申请正规接口"))
    issues.append((
        "两源时间均为 portal 收录时间，非交易所官方披露时刻",
        "全局",
        "所有事件研究的时点基准需明确标注；必要时获取交易所披露流水校准",
    ))

    add("| # | 问题 | 影响范围 | 建议 |")
    add("|---|---|---|---|")
    for i, (desc, scope, fix) in enumerate(issues, start=1):
        add(f"| {i} | {desc} | {scope} | {fix} |")
    add("")

    # 8 -----------------------------------------------------------------
    add("## 8. 最终结论")
    add("")
    add("### 推荐数据源")
    add("")
    if cn_precision["minute"] == total and len(pdf_ok) == total:
        add("- **巨潮资讯网**：公告原文与日期基准的权威参照，20/20 可获取 PDF、可稳定拿到到分钟的时刻。")
    elif cn_precision["minute"] > 0 and len(pdf_ok) == total:
        add(f"- **巨潮资讯网**：作为公告原文与发布日期的权威参照。"
            f"PDF {len(pdf_ok)}/{total} 可获取；但只有 {cn_precision['minute']}/{total} 条具备到分钟的时刻，"
            f"其余 {cn_precision['day']} 条仅有日期。")
    else:
        add("- **巨潮资讯网**：作为主要参照，但存在时间精度或文件获取缺口，需按上表分层处理。")
    add("")
    add("### 不推荐 / 仅作辅助")
    add("")
    em_minute = em_precision["minute"]
    add(f"- **东方财富**：本次命中 {len(em_found)}/{total}，其中 {em_minute} 条有到分钟的时刻、"
        f"{em_precision['day']} 条仅有日期。定位为**交叉校验与补充**，不作为时间基准。")
    add("")

    add("### 是否允许进入下一阶段")
    add("")
    blocking = bool(blocked) or cn_precision["minute"] == 0 or len(pdf_ok) < total * 0.8
    if not blocking:
        add("**有条件允许。** 数据链路满足「原文可复现 + 日期可靠」的最低要求，可以进入阶段四（端到端穿透）。")
        add("")
        add("进入前必须接受三条限制：")
        add("")
        add(f"1. **只有 {cn_precision['minute']}/{total} 条事件具备到分钟的时刻**，其余只能按次日开盘处理。"
            "任何「盘中反应」类策略假设在当前数据下都不可验证。")
        add("2. 时间戳是 portal 收录时间，不是交易所官方披露时刻——所有关于「信息何时可得」的推断都要带这个保留。")
        add("3. 东财的日期口径与巨潮不同（notice_date 可能是公告日期），跨源比对必须以 display_time 为准。")
    else:
        add("**暂不允许。** 数据链路存在阻塞项，需先修复上表问题再评估。")
        add("")
        add("这不是开发失败：探针的价值就是在写策略之前发现「数据不可信」。")
    add("")

    add("## 附：采集过程备注")
    add("")
    if notes:
        for note in notes:
            add(f"- {note}")
    else:
        add("- 无")
    add("")
    add("稳定性复检（同一窗口二次抓取，比较 announcementId 集合是否为子集）：")
    add("")
    add("| 窗口 | 首次候选数 | 二次返回数 | 一致 |")
    add("|---|---|---|---|")
    for d in stability.get("detail", []):
        add(f"| {d['window']} | {d['first']} | {d['second']} | {'是' if d['consistent'] else '否'} |")
    add("")
    add("> 首次候选数已经过板块过滤与附件排除，与二次返回的原始条数不同口径，"
        "因此判断依据是「首次的 id 集合是否为二次的子集」，而不是两个数字相等。")
    add("")
    return "\n".join(lines)
