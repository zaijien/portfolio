"""把项目根目录加入 sys.path，使 `import store / agents / models` 无需安装即可用。

刻意不使用 `pip install -e .`：阶段一不引入构建系统，减少一处失败点。
"""

from __future__ import annotations

import sys
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def isolated_proxy_environment(monkeypatch):
    """Offline tests should not inherit workstation proxy settings."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                 "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
