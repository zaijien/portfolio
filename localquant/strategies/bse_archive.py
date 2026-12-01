"""Check an archived BSE static security file against its delivery proof and official count."""

from datetime import date
from hashlib import sha256
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from pydantic import Field

from data_layer.sources.bse_statistics import parse_daily_count
from strategies.all_a_evidence import CODES, BenchmarkRequest, Day, Evidence, Record, Roster

FILENAME = re.compile(r"bj_securityinfo_([0-9]{8})\.xml")
ROW_FIELDS = {"SecurityID", "SecurityIDSource", "SecurityType", "Symbol", "ListDate", "ISIN"}


class SnapshotDelivery(Record):
    session: Day
    evidence: Evidence


class OfficialCount(Record):
    market: str
    date: Day
    count: int = Field(gt=0)
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def _tag(node) -> str:
    return node.tag.rsplit("}", 1)[-1]


def parse_security_file(path: Path, session: str, payload: bytes) -> list[dict]:
    date_key = session.replace("-", "")
    match = FILENAME.fullmatch(path.name)
    if not match or match.group(1) != date_key:
        raise ValueError("北交所证券文件名与目标交易日不符")
    # Official archives may use GB18030; handle UTF-8 exports with the same fields.
    try:
        source = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        source = payload.decode("gb18030")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", source, flags=re.I):
        raise ValueError("证券 XML 包含外部声明或实体定义")
    try:
        root = ET.fromstring(source)
    except ET.ParseError as error:
        raise ValueError("证券 XML 结构不可读") from error

    rows = []
    for node in root.iter():
        children = [item for item in node if _tag(item) in ROW_FIELDS]
        values = {_tag(item): (item.text or "").strip() for item in children}
        if "SecurityID" not in values:
            continue
        if len(values) != len(children) or not values.get("SecurityType") or not values.get("SecurityIDSource"):
            raise ValueError("证券行缺少类别、代码源或存在重复字段")
        if values["SecurityType"] != "1" or values["SecurityIDSource"] != "106":
            continue
        code, listed = values["SecurityID"], values.get("ListDate", "")
        if not re.fullmatch(CODES["BSE"], code) or not re.fullmatch(r"[0-9]{8}", listed) or not values.get("Symbol"):
            raise ValueError("北交所普通股票行缺少有效证券代码、简称或上市日")
        iso_date = date.fromisoformat(listed).isoformat()
        if iso_date > session:
            raise ValueError("北交所普通股票行的上市日晚于文件交易日")
        rows.append({"code": code, "name": values["Symbol"], "list_date": iso_date,
                     "isin": values.get("ISIN") or None})
    if not rows or len({row["code"] for row in rows}) != len(rows):
        raise ValueError("北交所普通股为空或证券代码重复")
    return sorted(rows, key=lambda item: item["code"])


def inspect_snapshot(path: Path, delivery: SnapshotDelivery, count: OfficialCount, count_bytes: bytes,
                     request: BenchmarkRequest, securities: dict) -> dict:
    session = delivery.session
    if count.market != "BSE" or count.date != session or not request.start <= session <= request.end:
        raise ValueError("北交所证券文件、独立日报与请求日期不一致")
    if (sha256(count_bytes).hexdigest() != count.source_sha256
            or parse_daily_count(count_bytes, session.replace("-", "")) != count.count):
        raise ValueError("北交所独立日报原文指纹或数量与回执不符")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != delivery.evidence.source_sha256:
        raise ValueError("北交所证券原件与交付回执指纹不一致")
    rows = parse_security_file(path, session, raw)
    issues = []
    if not delivery.evidence.visible(session, request.cutoff_time):
        issues.append({"check": "snapshot_delivery_after_cutoff"})
    if len(rows) != count.count:
        issues.append({"check": "bse_official_count_mismatch", "parsed": len(rows), "official": count.count})

    by_code: dict[str, list[str]] = {}
    for key, security in securities.items():
        if (security.exchange != "BSE" or not security.identity.visible(session, request.cutoff_time)
                or security.list_date > session or security.delisted(session, request.cutoff_time)):
            continue
        aliases = [item for item in security.aliases
                   if item.effective <= session and item.evidence.visible(session, request.cutoff_time)]
        active_code = max(aliases, key=lambda item: item.effective).code if aliases else security.code
        by_code.setdefault(active_code, []).append(key)
    members = []
    for row in rows:
        keys = by_code.get(row["code"], [])
        if len(keys) != 1 or securities[keys[0]].list_date != row["list_date"]:
            issues.append({"check": "bse_security_identity_unverified", "code": row["code"]})
        else:
            members.append(keys[0])
    result = {"status": "data_blocked" if issues else "anchor_ready", "market": "BSE", "date": session,
              "decision_cutoff": request.decision_cutoff, "parsed_count": len(rows), "official_count": count.count,
              "source_sha256": delivery.evidence.source_sha256, "official_count_sha256": count.source_sha256,
              "rows": rows, "issues": issues}
    if not issues:
        result["anchor"] = Roster(securities=sorted(members), evidence=delivery.evidence).model_dump(mode="json")
    return result
