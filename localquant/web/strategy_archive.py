"""Immutable receipts and read-only checks for completed research tasks."""

from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import BinaryIO
from zipfile import ZIP_DEFLATED, ZipFile

from agents.strategy_research import save_report


RECEIPT = "archive.json"
RECEIPT_VERSION = 2
PDF_NAME = re.compile(r"[0-9a-f]{64}\.pdf")
STATE_FIELDS = ("id", "request", "approved_at", "approved_rules", "archive_required",
                "inputs_file_sha256", "sentiment_file_sha256", "experiment_id", "strategy_id")


def fingerprint(path: Path) -> str:
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def archive_files(folder: Path, report: dict) -> set[str]:
    files = {"inputs.json", "report.json"}
    if report.get("sentiment_archive") == "sentiment.json":
        files.add("sentiment.json")
    if report.get("announcement_archive") == "announcements/index.json":
        files.add("announcements/index.json")
        files.update(f"announcements/{entry.name}" for entry in (folder / "announcements").glob("*.pdf")
                     if PDF_NAME.fullmatch(entry.name))
    return files


def _audit_state(job: dict) -> dict:
    return {key: job[key] for key in STATE_FIELDS if key in job}


def _state_fingerprint(job: dict) -> str:
    content = json.dumps(_audit_state(job), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256(content.encode("utf-8")).hexdigest()


def save_receipt(folder: Path, job: dict, report: dict) -> None:
    save_report(folder / RECEIPT, {"schema_version": RECEIPT_VERSION, "job_id": job["id"], "engine": report["engine"],
                                   "approved_at": job["approved_at"], "approved_rules": job["approved_rules"],
                                   "state_sha256": _state_fingerprint(job),
                                   "files": {name: fingerprint(folder / name)
                                             for name in sorted(archive_files(folder, report))}})


def verify_archive(folder: Path, job: dict) -> dict:
    issues = []
    try:
        input_bytes = (folder / "inputs.json").read_bytes()
        inputs = json.loads(input_bytes)
        report = json.loads((folder / "report.json").read_bytes())
    except (OSError, ValueError) as exc:
        return {"status": "failed", "issues": [{"check": "input_or_report_unreadable", "detail": type(exc).__name__}]}

    if not isinstance(inputs, dict) or not isinstance(report, dict):
        return {"status": "failed", "issues": [{"check": "input_or_report_invalid"}]}

    def check(valid: bool, name: str, file: str | None = None) -> None:
        if not valid:
            issues.append({"check": name, **({"file": file} if file else {})})

    input_hash = job.get("inputs_file_sha256")
    if input_hash:
        check(sha256(input_bytes).hexdigest() == input_hash, "input_hash", "inputs.json")
    check(report.get("job_id") == job["id"], "job_id", "report.json")
    check(report.get("approved_at") == job.get("approved_at"), "approval_time", "report.json")
    plan = report.get("plan")
    check(isinstance(plan, dict) and plan.get("rules") == job.get("approved_rules"), "approved_rules", "report.json")
    if job.get("request", {}).get("comparison") == "all_a_momentum":
        tape, outcome = inputs.get("all_a_tape"), report.get("all_a_momentum")
        check(isinstance(tape, dict) and isinstance(outcome, dict) and bool(tape.get("sha256"))
              and tape.get("sha256") == outcome.get("tape_sha256")
              and tape.get("engine") == outcome.get("engine") == report.get("engine"), "frozen_inputs", "report.json")
    else:
        check("data" in inputs and inputs["data"] == report.get("frozen_inputs"), "frozen_inputs", "report.json")
    check(inputs.get("coverage") == report.get("coverage"), "coverage", "report.json")
    request = job.get("request", {})
    check(report.get("start") == request.get("start") and report.get("end") == request.get("end")
          and report.get("initial_cash") == request.get("initial_cash")
          and report.get("comparison", "standard") == request.get("comparison", "standard")
          and report.get("failure_condition", "") == request.get("failure_condition", "")
          and isinstance(report.get("stock_pool"), list)
          and all(isinstance(code, str) for code in report["stock_pool"])
          and set(report["stock_pool"]) == set(request.get("stocks", [])), "request", "report.json")

    expected = archive_files(folder, report)
    if "announcements/index.json" in expected:
        try:
            index = json.loads((folder / "announcements/index.json").read_bytes())
            signals = index.get("signals", [])
            if not isinstance(signals, list) or any(not isinstance(row, dict) for row in signals):
                raise ValueError("Invalid announcement index")
            for row in signals:
                name = row.get("file")
                if row.get("status") == "archived" or name is not None:
                    if isinstance(name, str) and PDF_NAME.fullmatch(name) and row.get("pdf_sha256") == name[:-4]:
                        expected.add(f"announcements/{name}")
                    else:
                        check(False, "announcement_reference", "announcements/index.json")
        except (AttributeError, OSError, ValueError):
            check(False, "announcement_index", "announcements/index.json")

    for name in sorted(expected):
        if name.endswith(".pdf"):
            try:
                check(fingerprint(folder / name) == Path(name).stem, "announcement_hash", name)
            except OSError:
                check(False, "file_missing", name)

    archive = folder / RECEIPT
    required_version = report.get("archive_receipt_version")
    if not archive.is_file():
        check(not (job.get("archive_required") or required_version), "receipt_missing", RECEIPT)
        for name in sorted(expected):
            check((folder / name).is_file(), "file_missing", name)
        if job.get("sentiment_file_sha256") and (folder / "sentiment.json").is_file():
            try:
                check(fingerprint(folder / "sentiment.json") == job["sentiment_file_sha256"], "file_hash", "sentiment.json")
            except OSError:
                check(False, "file_missing", "sentiment.json")
        return {"status": "failed" if issues else "legacy", "issues": issues}

    try:
        receipt = json.loads(archive.read_bytes())
        manifest = receipt["files"]
        if not isinstance(manifest, dict):
            raise ValueError("Invalid files manifest")
        version = receipt.get("schema_version")
        check(version in (1, RECEIPT_VERSION) and (required_version is None or version == required_version)
              and receipt.get("job_id") == job["id"]
              and receipt.get("engine") == report.get("engine")
              and receipt.get("approved_at") == job.get("approved_at")
              and receipt.get("approved_rules") == job.get("approved_rules"), "receipt_metadata", RECEIPT)
        if version == RECEIPT_VERSION:
            check(receipt.get("state_sha256") == _state_fingerprint(job), "state_hash", "state.json")
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return {"status": "failed", "issues": [*issues, {"check": "receipt_invalid", "file": RECEIPT}]}
    check(expected == set(manifest), "file_list", RECEIPT)
    recorded_pdfs = {name for name in manifest if name.startswith("announcements/")
                     and PDF_NAME.fullmatch(name.removeprefix("announcements/"))}
    for name in sorted(expected | recorded_pdfs):
        path = folder / name
        try:
            check(fingerprint(path) == manifest.get(name), "file_hash", name)
        except OSError:
            check(False, "file_missing", name)
    return {"status": "failed" if issues else "verified", "issues": issues,
            "files_checked": len(expected)}


def write_bundle(folder: Path, job: dict, target: BinaryIO) -> dict:
    """Stage a checked copy, then write only research archive members to a ZIP."""
    if job.get("status") != "completed":
        raise ValueError("任务完成后才可导出归档")
    source_root = folder.resolve()
    with TemporaryDirectory(prefix="localquant-archive-") as temporary:
        stage = Path(temporary)

        def stage_file(name: str) -> None:
            source = folder / name
            if not source.resolve().is_relative_to(source_root):
                raise ValueError("归档文件指向任务目录以外")
            destination = stage / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            copyfile(source, destination)

        stage_file("report.json")
        try:
            report = json.loads((stage / "report.json").read_bytes())
        except ValueError as exc:
            raise ValueError("归档报告格式无效") from exc
        if not isinstance(report, dict):
            raise ValueError("归档报告格式无效")
        files = archive_files(folder, report)
        if (folder / RECEIPT).is_file():
            files.add(RECEIPT)
        for name in sorted(files - {"report.json"}):
            stage_file(name)
        state = {**_audit_state(job), "status": job["status"]}
        (stage / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        result = verify_archive(stage, state)
        if result["status"] == "failed":
            raise ValueError("归档校验失败，无法导出。请先查看校验结果。")
        with ZipFile(target, "w", compression=ZIP_DEFLATED) as package:
            for name in sorted(files | {"state.json"}):
                package.write(stage / name, arcname=name)
        return result
