from hashlib import sha256

import pytest

from data_layer.sources.baostock_results import read_complete_rows
from data_layer.sources.bse_statistics import parse_daily_count
from scripts.audit_all_a_data import build_rosters, capture_bse_counts, coverage_report
from strategies.all_a_evidence import BenchmarkRequest, EvidenceSet
from strategies.all_a_history import RosterHistory, SourceFiles, membership_hash, reconstruct


def fixture(root):
    def proof(text, available="2025-06-20T12:00:00+08:00", host="primary.test"):
        raw = text.encode("utf-8")
        digest = sha256(raw).hexdigest()
        (root / digest).write_bytes(raw)
        return {"source_url": f"https://{host}/{text}", "source_sha256": digest,
                "available_at": available, "fetched_at": "2026-11-26T14:00:00+08:00"}

    days = ["2025-06-23", "2025-06-24", "2025-06-25"]
    keys = ["BSE:835185@2021-11-15", "BSE:920010@2025-06-24"]
    securities = {
        keys[0]: {"exchange": "BSE", "board": "bse", "code": "835185", "list_date": "2021-11-15", "name": "A",
                  "identity": proof("identity-a"), "aliases": [{"code": "920185", "effective": days[2],
                                                                "evidence": proof("code-switch")}]},
        keys[1]: {"exchange": "BSE", "board": "bse", "code": "920010", "list_date": days[1], "name": "B",
                  "identity": proof("identity-b")},
    }
    roster = {
        "exchange": "BSE", "anchor_day": days[0], "anchor": {"securities": [keys[0]], "evidence": proof("anchor")},
        "change_coverage": {"start": days[0], "end": days[-1], "evidence": proof("complete-archive")},
        "changes": [{"security": keys[1], "effective": days[1], "action": "add",
                     "evidence": proof("after-cutoff", f"{days[1]}T15:00:01+08:00")}],
        "independent": {
            day: {"count": len(members), "members_sha256": membership_hash(members),
                  "evidence": proof(f"counter-{index}", "2026-11-26T13:00:00+08:00", "independent.test")}
            for index, (day, members) in enumerate(zip(days, ({keys[0]}, set(keys), set(keys)), strict=True))
        },
    }
    data = EvidenceSet.model_validate({"scope": "full_market", "securities": securities,
                                      "calendars": {"BSE": {"start": days[0], "end": days[-1],
                                                           "sessions": days, "evidence": proof("calendar")}},
                                      "rosters": {}, "statuses": {}, "quotes": {}, "openings": {},
                                      "action_coverage": {}, "actions": []})
    return days, keys, roster, data


def test_roster_rebuild_keeps_same_security_at_code_switch_and_excludes_late_evidence(tmp_path):
    days, keys, raw, data = fixture(tmp_path)
    rows, report = reconstruct(RosterHistory.model_validate(raw), days, data.securities, SourceFiles(tmp_path))
    assert list(rows) == [days[0], days[2]]
    assert rows[days[0]].securities == [keys[0]]
    assert rows[days[2]].securities == keys
    assert report["issues_by_type"] == {"roster_change_published_after_cutoff": 1}
    assert rows[days[2]].evidence.available_at.startswith(days[1])
    compiled, operations = build_rosters(data, BenchmarkRequest(start=days[0], end=days[-1]),
                                         [RosterHistory.model_validate(raw)], tmp_path)
    assert not compiled.coverage_review
    assert operations[0]["verified_sessions"] == 2
    audited = coverage_report(compiled, BenchmarkRequest(start=days[0], end=days[-1]))
    assert audited["markets"]["BSE"]["missing_roster_sessions"] == [days[1]]


def test_roster_crosscheck_mismatch_and_missing_original_block(tmp_path):
    days, _, raw, data = fixture(tmp_path)
    raw["independent"][days[0]]["members_sha256"] = "1" * 64
    digest = raw["independent"][days[2]]["evidence"]["source_sha256"]
    (tmp_path / digest).unlink()
    rows, report = reconstruct(RosterHistory.model_validate(raw), days, data.securities, SourceFiles(tmp_path))
    assert not rows
    assert report["issues_by_type"] == {"roster_independent_check_mismatch": 1,
                                       "roster_change_published_after_cutoff": 1,
                                       "roster_independent_check_unavailable": 1}


def test_sdk_can_not_silently_end_on_a_full_page(monkeypatch):
    from baostock.common import contants

    monkeypatch.setattr(contants, "BAOSTOCK_PER_PAGE_COUNT", 2)

    class Response:
        fields = ["code"]
        error_code = "0"
        cur_page_num = "1"
        cur_row_num = 0
        data = [["a"], ["b"]]

        def next(self):
            return self.cur_row_num < len(self.data)

        def get_row_data(self):
            self.cur_row_num += 1
            return self.data[self.cur_row_num - 1]

    with pytest.raises(RuntimeError, match="分页未能确认完整"):
        read_complete_rows(Response(), "名单")

    response = Response()
    response.data = [["a"]]
    assert read_complete_rows(response, "名单") == [{"code": "a"}]


def test_bse_counts_use_exact_date_and_resume_from_original(tmp_path, monkeypatch):
    from hashlib import sha256
    from scripts import audit_all_a_data

    session = "2025-06-23"
    raw = b'localquant_report([{"xxzrlx":"1","rq":"20250623","gpgsjs":333},{"xxzrlx":"2","rq":"20250623","gpgsjs":267}]);'
    assert parse_daily_count(raw, "20250623") == 267
    with pytest.raises(ValueError, match="日期匹配"):
        parse_daily_count(raw, "20250624")
    calls = []

    def fake(client, day):
        calls.append(day)
        return {"market": "BSE", "date": day, "count": 267, "source_sha256": sha256(raw).hexdigest()}, raw

    monkeypatch.setattr(audit_all_a_data, "daily_count", fake)
    assert capture_bse_counts([session], tmp_path)["fetched"] == 1
    assert capture_bse_counts([session], tmp_path)["reused"] == 1
    assert calls == [session]
    (tmp_path / "raw" / sha256(raw).hexdigest()).write_bytes(b"damaged")
    assert capture_bse_counts([session], tmp_path)["missing_sessions"] == [session]


def test_bse_archived_file_needs_release_proof_count_and_matching_identity(tmp_path):
    from strategies.bse_archive import OfficialCount, SnapshotDelivery, inspect_snapshot, parse_security_file

    dates, keys, _, master = fixture(tmp_path)
    session = dates[0]
    request = BenchmarkRequest(start=session, end=dates[-1])
    path = tmp_path / "bj_securityinfo_20250623.xml"
    raw = ('<?xml version="1.0" encoding="GB18030"?><SecurityInfo xmlns="urn:example">'
           '<Security><SecurityID>835185</SecurityID><SecurityIDSource>106</SecurityIDSource>'
           '<SecurityType>1</SecurityType><Symbol>样例</Symbol><ListDate>20211115</ListDate></Security>'
           '<Security><SecurityID>100044</SecurityID><SecurityIDSource>106</SecurityIDSource>'
           '<SecurityType>7</SecurityType></Security></SecurityInfo>').encode("gb18030")
    path.write_bytes(raw)
    count_raw = b'[{"xxzrlx":"2","rq":"20250623","gpgsjs":1}]'
    count = OfficialCount(market="BSE", date=session, count=1, source_sha256=sha256(count_raw).hexdigest())
    envelope = {"source_url": "https://data.example/bse-archive", "source_sha256": sha256(raw).hexdigest(),
                "available_at": "2025-06-20T17:30:00+08:00", "fetched_at": "2026-11-26T10:00:00+08:00"}
    delivery = SnapshotDelivery(session=session, evidence=envelope)
    result = inspect_snapshot(path, delivery, count, count_raw, request, master.securities)
    assert result["status"] == "anchor_ready" and result["anchor"]["securities"] == [keys[0]]
    assert result["rows"][0]["name"] == "样例"
    result = inspect_snapshot(path, delivery, count, count_raw, request, {})
    assert result["issues"] == [{"check": "bse_security_identity_unverified", "code": "835185"}]
    assert result["status"] == "data_blocked" and "anchor" not in result
    late = SnapshotDelivery(session=session, evidence={**envelope, "available_at": f"{session}T15:00:01+08:00"})
    result = inspect_snapshot(path, late, count, count_raw, request, master.securities)
    assert result["issues"] == [{"check": "snapshot_delivery_after_cutoff"}]
    with pytest.raises(ValueError, match="目标交易日不符"):
        parse_security_file(path, dates[1], raw)
    with pytest.raises(ValueError, match="实体"):
        parse_security_file(path, session, b'<!DOCTYPE a [<!ENTITY e "a">]><a>&e;</a>')
    with pytest.raises(ValueError, match="指纹"):
        inspect_snapshot(path, delivery, count, b'[]', request, master.securities)
