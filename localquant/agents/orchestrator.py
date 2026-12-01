"""调度器：只认注册表，不认具体 Agent。

这是契约铁律 R5 的实现方式——**新增 Agent 不得修改这个文件**。

做法不是「约定大家别改」，而是让这个文件根本不需要知道有哪些 Agent：
它扫描 `agents/` 目录下所有以 `_agent.py` 结尾的模块并导入，
各模块在导入时自行 `register()`。

因此新增一个专业 Agent 只需要两步：
  1. 新建 `agents/xxx_agent.py`；
  2. 在里面调用 `register(AgentSpec(...))`。

不碰这里，不碰 main.py，不碰其他 Agent。
"""

from __future__ import annotations

import importlib
import pkgutil
import sys
from typing import Any

import agents as agents_package

from agents.contract import (
    AgentReport,
    AgentSpec,
    AgentTask,
    all_agents,
    get,
    validate_conclusion,
)

_discovered = False


def ensure_agents_loaded() -> list[str]:
    """导入所有 `*_agent.py` 模块，触发它们的自注册。

    幂等：多次调用只扫描一次。
    """
    global _discovered
    if _discovered:
        return [spec.name for spec in all_agents()]

    for module_info in pkgutil.iter_modules(agents_package.__path__):
        if module_info.name.endswith("_agent"):
            importlib.import_module(f"agents.{module_info.name}")
    _discovered = True
    return [spec.name for spec in all_agents()]


def reset() -> None:
    """清掉发现标记，并卸载已导入的 Agent 模块。

    卸载模块是必须的：`clear_registry()` 之后如果不重新执行模块代码，
    自注册就不会再发生，测试里会看到「明明有文件却显示未注册」的假象。
    """
    global _discovered
    _discovered = False
    for module_name in [
        name for name in sys.modules
        if name.startswith("agents.") and name.split(".")[-1].endswith("_agent")
    ]:
        sys.modules.pop(module_name, None)


def list_agents() -> list[AgentSpec]:
    ensure_agents_loaded()
    return all_agents()


def run_agent(name: str, task: AgentTask) -> AgentReport:
    """执行一个 Agent 并做契约校验。

    校验失败直接抛 ContractViolation——**不允许把不合格报告放行**，
    否则下游会把格式问题当成分析结论。
    """
    ensure_agents_loaded()
    spec = get(name)
    report = spec.run(task)
    if not isinstance(report, AgentReport):
        raise TypeError(f"{name} 返回了 {type(report).__name__}，契约要求 AgentReport")
    if report.agent_name != spec.name:
        raise ValueError(
            f"报告的 agent_name={report.agent_name!r} 与注册名 {spec.name!r} 不一致"
        )
    validate_conclusion(report, spec.conclusion_schema)
    return report


def run_all(task: AgentTask, names: list[str] | None = None) -> dict[str, Any]:
    """按名称或全部已注册 Agent 依次执行。

    单个 Agent 失败不影响其他 Agent——但失败原因会被完整记录，
    不允许静默跳过（跳过会让「系统整体正常」变成一个假象）。
    """
    ensure_agents_loaded()
    targets = names or [spec.name for spec in all_agents()]
    results: dict[str, Any] = {}
    for name in targets:
        try:
            results[name] = run_agent(name, task)
        except Exception as exc:  # noqa: BLE001 - 需要记录任意失败
            results[name] = exc
    return results
