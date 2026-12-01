"""Reproduce v1 all-A runs with their pinned source files."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from strategies.action_ledger import fingerprint

V1 = "localquant-all-a-v1"
REVISION = "15d7e50eb017f927135cad7784cb4a14c848e7a3"
CHILD = """
import json, sys
sys.path.insert(0, ".")
from strategies.all_a_benchmark import replay
from strategies.all_a_validation import AllAValidationPlan, register, validate
operation, data = json.load(sys.stdin)
if operation == "replay":
    result = replay(data["tape"])
elif operation == "register":
    result = register(data["tape"], AllAValidationPlan.model_validate(data["plan"]))
else:
    result = validate(data["tape"], data["receipt"])
print(json.dumps(result, ensure_ascii=False, allow_nan=False))
"""


def replay_v1(tape: dict, operation: str = "replay", **arguments) -> dict:
    if operation not in ("replay", "register", "validate"):
        raise ValueError("未知的全 A v1 复算入口")
    if tape.get("engine") != V1 or tape.get("sha256") != fingerprint({key: value for key, value in tape.items()
                                                                    if key != "sha256"}):
        raise ValueError("全 A v1 冻结资料指纹不符")
    root = Path(__file__).resolve().parents[1]
    with TemporaryDirectory(prefix="localquant-all-a-v1-") as folder:
        directory = Path(folder)
        source = directory / "source.zip"
        exported = subprocess.run(
            ["git", "-c", f"safe.directory={root.as_posix()}", "archive", "--format=zip",
             "--output", str(source), REVISION],
            cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        if exported.returncode:
            raise ValueError("无法从本地 Git 读取全 A v1 固定提交：" + exported.stderr.strip())
        tree = directory / "tree"
        with ZipFile(source) as archive:
            archive.extractall(tree)
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c", CHILD],
            cwd=tree, input=json.dumps([operation, {"tape": tape, **arguments}], ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", timeout=180,
        )
        if result.returncode:
            raise ValueError("全 A v1 原版本复算失败：" + result.stderr.strip())
        return json.loads(result.stdout)
