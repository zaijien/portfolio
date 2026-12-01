from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest

from agents.strategy_research import save_report
from scripts.verify_strategy_archive import main
from web.strategy_archive import save_receipt, verify_archive, write_bundle


def make_archive(folder, *, receipt_version=None):
    job = {"id": "a" * 32, "status": "completed", "approved_rules": {"lookback": 20}, "approved_at": "test",
           "request": {"stocks": ["603386"], "start": "2025-01-01", "end": "2025-02-01", "initial_cash": 1000}}
    inputs = {"data": {}, "coverage": {}}
    report = {"job_id": job["id"], "plan": {"rules": job["approved_rules"]}, "approved_at": "test",
              "stock_pool": ["603386"], "start": "2025-01-01", "end": "2025-02-01", "initial_cash": 1000,
              "frozen_inputs": {}, "coverage": {}, "engine": "test",
              "announcement_archive": "announcements/index.json"}
    if receipt_version is not None:
        report["archive_receipt_version"] = receipt_version
        job["archive_required"] = True
    save_report(folder / "inputs.json", inputs)
    save_report(folder / "report.json", report)
    return job, report


def test_legacy_announcement_checks_missing_and_mutated_original(tmp_path):
    job, _ = make_archive(tmp_path)
    pdf = b"%PDF-1.4 test"
    digest = sha256(pdf).hexdigest()
    name = f"{digest}.pdf"
    save_report(tmp_path / "announcements/index.json", {"signals": [
        {"status": "archived", "file": name, "pdf_sha256": digest},
        {"status": "original_unavailable", "file": None},
    ]})
    path = tmp_path / "announcements" / name
    assert verify_archive(tmp_path, job)["status"] == "failed"
    path.write_bytes(pdf)
    assert verify_archive(tmp_path, job)["status"] == "legacy"
    path.write_bytes(b"different")
    assert {"check": "announcement_hash", "file": f"announcements/{name}"} in verify_archive(tmp_path, job)["issues"]


def test_offline_check_distinguishes_legacy_verified_and_invalid(tmp_path, capsys):
    job, report = make_archive(tmp_path)
    save_report(tmp_path / "announcements/index.json", {"signals": []})
    save_report(tmp_path / "state.json", job)
    assert main([str(tmp_path)]) == 2
    assert '"legacy"' in capsys.readouterr().out
    save_receipt(tmp_path, job, report)
    assert main([str(tmp_path)]) == 0
    assert '"verified"' in capsys.readouterr().out
    (tmp_path / "state.json").write_text("[]", encoding="utf-8")
    assert main([str(tmp_path)]) == 1
    assert '"state_invalid"' in capsys.readouterr().out


def test_export_contains_only_audited_files_and_stops_on_mutation(tmp_path):
    folder = tmp_path / "job"
    job, report = make_archive(folder)
    save_report(folder / "announcements/index.json", {"signals": []})
    (folder / "unrelated.txt").write_text("exclude", encoding="utf-8")
    contents = BytesIO()
    assert write_bundle(folder, job, contents)["status"] == "legacy"
    with ZipFile(contents) as package:
        assert set(package.namelist()) == {"inputs.json", "report.json", "announcements/index.json", "state.json"}
        package.extractall(tmp_path / "offline")
    assert main([str(tmp_path / "offline")]) == 2
    save_receipt(folder, job, report)
    featured = BytesIO()
    assert write_bundle(folder, job, featured)["status"] == "verified"
    with ZipFile(featured) as package:
        package.extractall(tmp_path / "verified")
    assert main([str(tmp_path / "verified")]) == 0
    (folder / "report.json").write_bytes((folder / "report.json").read_bytes() + b" ")
    with pytest.raises(ValueError, match="归档校验失败"):
        write_bundle(folder, job, BytesIO())
    (folder / "report.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="归档报告格式无效"):
        write_bundle(folder, job, BytesIO())


def test_current_archive_checks_stable_state_and_requires_receipt(tmp_path):
    job, report = make_archive(tmp_path, receipt_version=2)
    save_report(tmp_path / "announcements/index.json", {"signals": []})
    save_receipt(tmp_path, job, report)
    assert verify_archive(tmp_path, job)["status"] == "verified"

    job.pop("archive_required")
    assert {"check": "state_hash", "file": "state.json"} in verify_archive(tmp_path, job)["issues"]
    (tmp_path / "archive.json").unlink()
    assert verify_archive(tmp_path, job) == {
        "status": "failed", "issues": [{"check": "receipt_missing", "file": "archive.json"}],
    }
