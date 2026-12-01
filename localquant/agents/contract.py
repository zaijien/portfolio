"""LocalQuant Agent 报告契约 v0。

这个文件是全系统的接口边界。规则很简单：**公共字段不可扩展，conclusion 可以。**

契约不是凭空设计的，每一条铁律都对应这个项目里真实踩过的坑：

| 铁律 | 来自哪个坑 |
|---|---|
| R1 必须含 ≥1 个可检验预测 | H3-002 报告里 85 条判断，零条能转成交易或评价 |
| R2 引文必须可定位 | 93/93 定位校验拦住了 14% 的编造引文 |
| R3 as_of 必填 | 探针发现 12/20 公告只有日期，被误记成「凌晨 0 点」 |
| R4 公共字段禁扩展 | 若放任，每个 Agent 会自造一套，最后无法协作 |
| R5 接入新 Agent 不改 orchestrator | 「标准」只能用新 Agent 来证明，不能用文档证明 |
| R6 概率必须声明校准状态 | H3-003：未校准的 0.7 只是看起来科学的数字 |

用法：

    from agents.contract import AgentReport, PredictionClaim, register

    register(AgentSpec(name="market", version="v0", run=run_market))

orchestrator 只认注册表，不认具体 Agent——这是 R5 的实现方式。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CONTRACT_VERSION = "v0"

Direction = Literal["up", "flat", "down", "unknown"]
Calibration = Literal["uncalibrated", "calibrated", "not_applicable"]


class ContractViolation(ValueError):
    """报告不满足契约。抛出即拒绝该报告，不允许「凑合入库」。"""


# ---------------------------------------------------------------------------
# 证据
# ---------------------------------------------------------------------------


class Evidence(BaseModel):
    """一条证据。要么是可定位的原文摘录，要么是可复现的数值。"""

    model_config = ConfigDict(extra="forbid")

    claim: str = Field(min_length=1)
    locator: str = Field(min_length=1, description="页码/段落/表名/字段名，必须能让别人回到源头")
    quote: str | None = Field(default=None, description="原文逐字摘录（有原文时必填）")
    value: float | None = Field(default=None, description="数值证据（无原文时使用）")
    source_url: str | None = None
    publish_date: str | None = None
    #: 由生产方程序校验后填写；契约要求「有 quote 就必须为 True」
    quote_locatable: bool | None = None

    @model_validator(mode="after")
    def _quote_rules(self) -> "Evidence":
        if self.quote is not None:
            # R2：不可定位的引文视为幻觉，直接拒绝
            if self.quote_locatable is not True:
                raise ValueError(
                    "带 quote 的证据必须经程序定位校验通过（quote_locatable=True）；"
                    "定位不到的引文视为幻觉，不允许进入报告"
                )
        elif self.value is None:
            raise ValueError("证据必须提供 quote 或 value 之一")
        return self


# ---------------------------------------------------------------------------
# 可检验预测
# ---------------------------------------------------------------------------


class PredictionClaim(BaseModel):
    """任何 Agent 都必须能给出这个，否则它无法被评价（R1）。

    注意 `calibration` 字段：**没有标 calibrated 的概率不得进入决策**。
    这条是 H3-003 的直接产物——未校准的 0.7 不能当 70% 用。
    """

    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, description="标的：股票代码 / 指数 / 组合名")
    metric: str = Field(min_length=1, description="被预测的量，如 forward_return_5d / up_5d")
    horizon_days: int = Field(gt=0, le=250)
    direction: Direction
    p_up: float | None = Field(default=None, ge=0, le=1)
    p_flat: float | None = Field(default=None, ge=0, le=1)
    p_down: float | None = Field(default=None, ge=0, le=1)
    calibration: Calibration = "uncalibrated"
    falsification: list[str] = Field(min_length=1, description="什么情况下这个预测被推翻")

    @model_validator(mode="after")
    def _probability_rules(self) -> "PredictionClaim":
        probs = (self.p_up, self.p_flat, self.p_down)
        present = [p for p in probs if p is not None]
        if present and len(present) != 3:
            raise ValueError("要么三个概率都给，要么都不给")
        if present:
            total = sum(present)
            if abs(total - 1.0) > 0.02:
                raise ValueError(f"三概率之和必须为 1（容差 0.02），当前 {total:.3f}")

            top = max(present)
            if self.direction == "unknown":
                if max(self.p_up, self.p_down) > 0.35:  # type: ignore[type-var]
                    raise ValueError("direction=unknown 时不得给出明显的方向性概率（p_up/p_down ≤ 0.35）")
            else:
                named = {"up": self.p_up, "flat": self.p_flat, "down": self.p_down}
                if abs(named[self.direction] - top) > 0.02:  # type: ignore[arg-type]
                    raise ValueError(
                        f"direction={self.direction} 必须是对应概率的最大值；"
                        "方向与概率自相矛盾说明模型在自欺"
                    )
        if self.calibration == "calibrated" and not present:
            raise ValueError("声明 calibrated 却没有概率，无法校准")
        return self


# ---------------------------------------------------------------------------
# 发现
# ---------------------------------------------------------------------------


class FindingStructured(BaseModel):
    """结构化的 Finding 声明（**全部可选**）。

    这是**降级完成后**的产物：输入侧先用宽松方式接收（见 Finding.structured_raw），
    由 combo 层做严格类型检查与 A/B 类分类，通过后才构造本模型。
    因此这里的 `Literal` 不会导致「整块解析失败 → 连 Finding 一起丢」。

    设计依据：docs/FINDING-STRUCTURED-FIELDS-设计.md
    """

    model_config = ConfigDict(extra="forbid")

    #: 只是线索，永不直接成为身份；subject_id 由程序解析（§2.3）
    subject_hint: str | None = None
    predicate: str | None = None
    value: float | None = None
    unit: Literal["CNY", "pct", "ratio", "count", "days", "none"] | None = None
    measurement_basis: str | None = None
    time_window: str | None = None
    #: 相对窗口的起算时间（如公告发布日）。缺省表示以 task.as_of 为锚点。
    #: 程序会校验它不得晚于 as_of——晚于即视为引入未来信息，窗口判不可用。
    window_anchor: str | None = None
    evidence_indexes: list[int] | None = None


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    key: str = Field(min_length=1, description="机器可读的字段名，如 trend_state")
    summary: str = Field(min_length=1, description="人类可读的一句话")
    value: float | str | None = None
    tags: list[str] = Field(default_factory=list)

    #: 上游字段名是 `structured`，内部字段名是 `structured_raw`。
    #: 三条同时成立才既不破坏兼容、又能做两阶段解析：
    #:   1. validation_alias="structured"  读上游原名
    #:   2. populate_by_name=True          允许内部按 structured_raw 构造
    #:   3. exclude=True                   旧报告 dumps 不新增键（C3 逐字节一致）
    #: 阶段一**不做任何类型校验**：字符串/数组/数字原样保存，
    #: 由 combo 层判定 A 类（整块拒绝）还是 B 类（字段级降级）。
    structured_raw: Any | None = Field(
        default=None, validation_alias="structured", exclude=True
    )


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


class AgentReport(BaseModel):
    """所有专业 Agent 的统一输出。"""

    model_config = ConfigDict(extra="forbid")

    # 身份与版本
    contract_version: str = CONTRACT_VERSION
    task_id: str = Field(min_length=1)
    agent_name: str = Field(min_length=1)
    agent_version: str = Field(min_length=1)
    #: analyst 必须产出可检验预测；evaluator 的产出本身就是评估结果（如 Quant/H3）
    agent_kind: Literal["analyst", "evaluator"] = "analyst"
    as_of: str = Field(min_length=1, description="信息截止时刻，带时区 ISO 8601")
    data_versions: list[str] = Field(default_factory=list)
    skill_versions: list[str] = Field(default_factory=list)

    # 内容
    findings: list[Finding] = Field(min_length=1)
    evidence: list[Evidence] = Field(min_length=1)
    uncertainty: list[str] = Field(min_length=1, description="不确定性来源，不得为空")
    missing_information: list[str] = Field(default_factory=list)

    # 结论：唯一允许各 Agent 自定的部分
    conclusion: dict[str, Any] = Field(default_factory=dict)

    # R1：分析型必须可检验；评估型必须给出可复核的指标
    predictions: list[PredictionClaim] = Field(default_factory=list)

    # 模型自评把握：仅诊断，**任何决策逻辑不得读取**
    self_confidence: float | None = Field(default=None, ge=0, le=1)
    metrics: dict[str, float] = Field(default_factory=dict)

    @field_validator("as_of")
    @classmethod
    def _require_tz(cls, value: str) -> str:
        try:
            moment = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"as_of 必须是 ISO 8601，得到 {value!r}") from exc
        if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
            raise ValueError("as_of 必须带时区（R3）")
        return value

    @model_validator(mode="after")
    def _report_rules(self) -> "AgentReport":
        if self.contract_version != CONTRACT_VERSION:
            raise ValueError(
                f"契约版本不匹配：报告 {self.contract_version}，系统 {CONTRACT_VERSION}"
            )

        # R1：分析型必须给出可检验预测；评估型必须给出可复核指标
        if self.agent_kind == "analyst" and not self.predictions:
            raise ValueError("分析型 Agent 必须给出至少一个可检验预测（R1）")
        if self.agent_kind == "evaluator" and not self.metrics:
            raise ValueError("评估型 Agent 必须给出至少一个可复核指标（R1）")

        # 同一标的不允许出现自相矛盾的两条预测
        seen: dict[tuple[str, str, int], str] = {}
        for claim in self.predictions:
            key = (claim.subject, claim.metric, claim.horizon_days)
            if key in seen and seen[key] != claim.direction:
                raise ValueError(f"同一 (subject, metric, horizon) 出现矛盾方向: {key}")
            seen[key] = claim.direction
        return self

    def uncalibrated_predictions(self) -> list[PredictionClaim]:
        return [p for p in self.predictions if p.calibration != "calibrated"]


# ---------------------------------------------------------------------------
# 注册表（R5 的实现）
# ---------------------------------------------------------------------------


@dataclass
class AgentTask:
    """传给 Agent 的最小输入。Agent 需要什么自己从 as_of 之前取。"""

    task_id: str
    as_of: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentSpec:
    name: str
    version: str
    run: Callable[[AgentTask], AgentReport]
    conclusion_schema: type[BaseModel] | None = None
    description: str = ""


_REGISTRY: dict[str, AgentSpec] = {}


def register(spec: AgentSpec) -> None:
    if spec.name in _REGISTRY:
        existing = _REGISTRY[spec.name]
        raise ValueError(f"Agent {spec.name!r} 已注册（版本 {existing.version}），不允许重复注册")
    _REGISTRY[spec.name] = spec


def get(name: str) -> AgentSpec:
    try:
        return _REGISTRY[name]
    except KeyError:
        raise KeyError(f"未注册的 Agent: {name!r}；已注册: {sorted(_REGISTRY)}") from None


def all_agents() -> list[AgentSpec]:
    return [_REGISTRY[name] for name in sorted(_REGISTRY)]


def clear_registry() -> None:
    """仅供测试使用。"""
    _REGISTRY.clear()


def validate_conclusion(report: AgentReport, schema: type[BaseModel] | None) -> None:
    """若 Agent 声明了 conclusion schema，则校验它。

    这样「公共字段统一、专业字段自定义」才能同时成立。
    """
    if schema is None:
        return
    try:
        schema.model_validate(report.conclusion)
    except Exception as exc:
        raise ContractViolation(
            f"{report.agent_name} 的 conclusion 不符合声明的 schema {schema.__name__}: {exc}"
        ) from exc
