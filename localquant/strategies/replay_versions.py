"""Readable instructions for archived engine versions."""

from pathlib import Path
from hashlib import sha256
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

REVISIONS = {
    "localquant-momentum-v2": "6396e62",
    "localquant-momentum-v3": "167c68c",
    "localquant-momentum-v4": "a1412e8",
    "localquant-momentum-v5": "7feb847",
}

EXECUTION_FILES = (
    "strategies/action_ledger.py", "strategies/corporate_actions.py", "strategies/momentum_experiment.py",
    "strategies/momentum_validation.py", "strategies/research_execution.py", "strategies/research_data.py",
    "strategies/return_attribution.py", "strategies/weekly_research.py", "quant/costs.py", "quant/rules_trading.py",
    "store/timeutil.py", "strategies/historical_pool.py", "strategies/security_history.py", "strategies/retirement.py",
    "strategies/dividend_tax.py", "strategies/replay_versions.py",
)


def engine_sources(root: Path | None = None, names: tuple[str, ...] = EXECUTION_FILES) -> dict[str, str]:
    root = root or Path(__file__).resolve().parents[1]
    if not names or set(names) - set(EXECUTION_FILES):
        raise ValueError("未登记的策略源文件范围")
    return {name: sha256((root / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest() for name in names}


def verify_engine_sources(root: Path, expected: dict) -> None:
    if not isinstance(expected, dict) or not expected:
        raise ValueError("归档缺少登记的源代码指纹")
    actual = engine_sources(root, tuple(expected))
    differences = sorted(name for name in expected if actual[name] != expected[name])
    if differences:
        raise ValueError("原始提交与登记源代码指纹不符：" + "、".join(differences))


def engine_hint(engine: str, current: str) -> str:
    revision = REVISIONS.get(engine)
    if revision:
        return (f"归档引擎 {engine}，当前为 {current}。请在独立检出使用原版提交 {revision}，"
                "或用本版 verify --original-version 自动隔离复算。"
                "同引擎的其他登记版本仍须核对 receipt.engine_sources 指纹。")
    return f"归档引擎 {engine} 与当前 {current} 不一致，请使用原归档登记的代码版本及指纹复算。"


def run_original(engine: str, arguments: list[str], *, expected_sources: dict | None = None) -> subprocess.CompletedProcess:
    """Execute a known local source revision in an isolated directory, without changing HEAD."""
    if engine not in REVISIONS:
        raise ValueError(f"未登记的归档引擎 {engine}")
    root = Path(__file__).resolve().parents[1]
    with TemporaryDirectory(prefix="localquant-replay-") as temporary:
        directory = Path(temporary)
        archive = directory / "source.zip"
        exported = subprocess.run(["git", "archive", "--format=zip", "--output", str(archive), REVISIONS[engine]],
                                  cwd=root, capture_output=True, text=True)
        if exported.returncode:
            raise ValueError("无法读取对应原始提交：" + exported.stderr.strip())
        tree = directory / "tree"
        with ZipFile(archive) as package:
            package.extractall(tree)
        if expected_sources is not None:
            verify_engine_sources(tree, expected_sources)
        return subprocess.run([sys.executable, "-X", "utf8", *arguments], cwd=tree, capture_output=True,
                              text=True, encoding="utf-8")
