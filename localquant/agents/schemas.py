"""Agent 之间的数据契约（§8.2）。

原则：Agent 之间不传自然语言结论，只传通过校验的结构化对象。
所有 LLM 输出必须能通过这里的 schema，失败即重试；重试耗尽记 failed 并计入失败率。

最有价值的一条约束是 Evidence.quote：它必须能在原文中定位。
编造的引文会匹配失败，这是抑制幻觉最便宜、最有效的手段。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agents.taxonomy import ALLOWED_EVENT_TYPES
from store import rules
from store.timeutil import now


class AnalysisContext(BaseModel):
    """一次分析的完整输入上下文。as_of 是硬约束，不是注释（§4.2）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(min_length=1)
    stock_code: str = Field(min_length=1)
    # F7：事件发生时刻允许未知。留空优于用 publish_time 顶替。
    event_time: datetime | None = None
    # 发布日期永远已知（migration 003）
    publish_date: str
    publish_time: datetime | None = None
    publish_time_precision: Literal["minute", "day", "unknown"]
    timestamp_confidence: float = Field(ge=0.0, le=1.0)
    ingest_time: datetime
    as_of: datetime
    source: str = Field(min_length=1)
    source_url: str = Field(min_length=1)

    @field_validator("stock_code")
    @classmethod
    def _valid_stock_code(cls, value: str) -> str:
        if not rules.is_valid_stock_code(value):
            raise ValueError(
                f"stock_code 必须是 6 位数字（如 '600000'），得到 {value!r}。"
                "sh600000 / 600000.SH 等写法一律不接受。"
            )
        return value

    @field_validator("event_time", "publish_time", "ingest_time", "as_of")
    @classmethod
    def _require_tz(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise ValueError("时间必须带时区（ADR-001 约束 1）")
        return value

    @model_validator(mode="after")
    def _check_consistency(self) -> "AnalysisContext":
        if not rules.is_valid_date(self.publish_date):
            raise ValueError(f"publish_date 必须是 YYYY-MM-DD，得到 {self.publish_date!r}")
        if self.publish_time is not None and self.publish_time.date().isoformat() != self.publish_date:
            raise ValueError("publish_time 与 publish_date 不同天，说明数据来自两条记录")
        # 精度 / 置信度 / 发布时间 三者自洽，与 SQL CHECK 同源
        rules.check(
            self.publish_time_precision,
            self.timestamp_confidence,
            self.publish_time.isoformat() if self.publish_time else None,
        )
        if self.publish_time is not None and self.ingest_time < self.publish_time:
            raise ValueError("ingest_time 不得早于 publish_time")
        if self.as_of > now():
            raise ValueError(f"as_of 不得晚于当前时间（未来函数）: {self.as_of.isoformat()}")
        if self.publish_time is not None and self.as_of < self.publish_time:
            raise ValueError(
                "as_of 早于 publish_time：分析引用了尚未公开的信息（未来函数）"
            )
        return self


class EvidenceDraft(BaseModel):
    """LLM 只负责给出论断与原文摘录。

    来源、时间一律不由模型填写——那是最容易被编造、也最容易被误用的字段
    （见 DATA-PROBE-001：数据源会用 00:00:00 冒充时刻）。
    """

    model_config = ConfigDict(extra="forbid")

    claim: str = Field(min_length=1, description="这条证据支持的论断")
    quote: str = Field(min_length=1, description="原文摘录，须能在原文中定位")
    locator: str = Field(min_length=1, description="页码 / 段落 / 表格位置，便于人工核对")


class Evidence(BaseModel):
    """写入数据库的证据：LLM 给出的部分 + 程序补齐的来源与时间。"""

    model_config = ConfigDict(extra="forbid")

    claim: str = Field(min_length=1)
    quote: str = Field(min_length=1)
    locator: str = Field(min_length=1)
    source_url: str = Field(min_length=1)
    publish_date: str
    publish_time: datetime | None = None
    #: 该引文是否在原文中定位成功（由程序校验，不由模型声明）
    quote_locatable: bool = False

    @field_validator("publish_date")
    @classmethod
    def _valid_date(cls, value: str) -> str:
        if not rules.is_valid_date(value):
            raise ValueError(f"publish_date 必须是 YYYY-MM-DD，得到 {value!r}")
        return value

    @field_validator("publish_time")
    @classmethod
    def _require_tz(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.tzinfo.utcoffset(value) is None):
            raise ValueError("publish_time 必须带时区")
        return value


class EventAnalysisDraftV2(BaseModel):
    """v2 契约：市场方向与交易动作**分开**两个字段。

    为什么必须拆（H3-001 的教训）：
      - `down` 是「预计负向价格反应」，不是「做空」；
      - A 股散户无法做空，down 的可执行动作是 `avoid`（回避）；
      - 把两者塞进一个字段，会让「正确预判下跌」被记成「一次失败的买入」。
    """

    model_config = ConfigDict(extra="forbid")

    event_type: str
    market_direction: Literal["up", "flat", "down", "unknown"]
    trading_action: Literal["buy", "watch", "avoid", "abstain"]
    action_reason: str = Field(min_length=1, description="为什么给出这个动作，一句话")
    horizon_days: int = Field(gt=0, le=60)
    p_up: float = Field(ge=0.0, le=1.0)
    confidence: float = Field(ge=0.0, le=1.0)
    magnitude: Literal["negligible", "small", "medium", "large"]
    evidence: list[EvidenceDraft] = Field(min_length=1)
    uncertainty: list[str] = Field(min_length=1)
    info_sufficiency: Literal["sufficient", "insufficient"]
    needs_more_info: list[str] = Field(default_factory=list)

    @field_validator("event_type")
    @classmethod
    def _known_event_type(cls, value: str) -> str:
        if value not in ALLOWED_EVENT_TYPES:
            raise ValueError(f"event_type 必须来自分类学，得到 {value!r}")
        return value

    @model_validator(mode="after")
    def _consistency(self) -> "EventAnalysisDraftV2":
        if self.info_sufficiency == "insufficient" and not self.needs_more_info:
            raise ValueError("判定信息不足时，必须具体说明还缺什么信息")
        if self.info_sufficiency == "sufficient" and self.needs_more_info:
            raise ValueError("判定信息充足时，needs_more_info 必须为空")
        # 方向与动作不得互相矛盾
        if self.trading_action == "buy" and self.market_direction != "up":
            raise ValueError("buy 只能对应 market_direction=up")
        if self.trading_action == "abstain" and self.info_sufficiency != "insufficient":
            raise ValueError("abstain 表示证据不足，info_sufficiency 必须为 insufficient")
        # flat 不得被当成 50% 上涨概率来暗示
        if self.market_direction == "flat" and self.p_up == 0.5 and self.confidence > 0.5:
            raise ValueError(
                "flat 表示没有方向性判断，不应同时给出 0.5 的高置信概率；"
                "请降低 confidence，或改为 unknown"
            )
        return self

    def to_analysis(self, ctx: "AnalysisContext", *, locatable: list[bool]) -> "EventAnalysisV2":
        if len(locatable) != len(self.evidence):
            raise ValueError("定位校验结果与证据条数不一致")
        evidence = [
            Evidence(
                claim=d.claim, quote=d.quote, locator=d.locator,
                source_url=ctx.source_url,
                publish_date=ctx.publish_time.date().isoformat() if ctx.publish_time else ctx.publish_date,
                publish_time=ctx.publish_time,
                quote_locatable=ok,
            )
            for d, ok in zip(self.evidence, locatable)
        ]
        return EventAnalysisV2(
            event_type=self.event_type,
            market_direction=self.market_direction,
            trading_action=self.trading_action,
            action_reason=self.action_reason,
            horizon_days=self.horizon_days,
            p_up=self.p_up,
            confidence=self.confidence,
            magnitude=self.magnitude,
            evidence=evidence,
            uncertainty=self.uncertainty,
            info_sufficiency=self.info_sufficiency,
            needs_more_info=self.needs_more_info,
        )


class EventAnalysisV2(BaseModel):
    """写入数据库的 v2 分析结果（来源与时间由程序补齐）。"""

    model_config = ConfigDict(extra="forbid")

    event_type: str
    market_direction: Literal["up", "flat", "down", "unknown"]
    trading_action: Literal["buy", "watch", "avoid", "abstain"]
    action_reason: str
    horizon_days: int
    p_up: float
    confidence: float
    magnitude: Literal["negligible", "small", "medium", "large"]
    evidence: list[Evidence]
    uncertainty: list[str]
    info_sufficiency: Literal["sufficient", "insufficient"]
    needs_more_info: list[str] = Field(default_factory=list)


class EventAnalysisDraft(BaseModel):
    """LLM 的结构化输出契约（不含来源与时间）。"""

    model_config = ConfigDict(extra="forbid")

    event_type: str
    direction: Literal["up", "down", "flat"]
    horizon_days: int = Field(gt=0, le=60)
    p_up: float = Field(ge=0.0, le=1.0)
    confidence: float = Field(ge=0.0, le=1.0)
    magnitude: Literal["negligible", "small", "medium", "large"]
    evidence: list[EvidenceDraft] = Field(min_length=1)
    uncertainty: list[str] = Field(min_length=1)
    info_sufficiency: Literal["sufficient", "insufficient"]
    needs_more_info: list[str] = Field(default_factory=list)

    @field_validator("event_type")
    @classmethod
    def _known_event_type(cls, value: str) -> str:
        if value not in ALLOWED_EVENT_TYPES:
            raise ValueError(f"event_type 必须来自分类学，得到 {value!r}")
        return value

    @model_validator(mode="after")
    def _info_gap_consistency(self) -> "EventAnalysisDraft":
        if self.info_sufficiency == "insufficient" and not self.needs_more_info:
            raise ValueError("判定信息不足时，必须具体说明还缺什么信息")
        if self.info_sufficiency == "sufficient" and self.needs_more_info:
            raise ValueError("判定信息充足时，needs_more_info 必须为空")
        return self

    def to_analysis(self, ctx: "AnalysisContext", *, locatable: list[bool]) -> "EventAnalysis":
        """把模型输出与程序已知的来源、时间、定位校验结果合成最终证据。"""
        if len(locatable) != len(self.evidence):
            raise ValueError("定位校验结果与证据条数不一致")
        evidence = [
            Evidence(
                claim=d.claim,
                quote=d.quote,
                locator=d.locator,
                source_url=ctx.source_url,
                publish_date=ctx.publish_time.date().isoformat() if ctx.publish_time else ctx.publish_date,
                publish_time=ctx.publish_time,
                quote_locatable=ok,
            )
            for d, ok in zip(self.evidence, locatable)
        ]
        return EventAnalysis(
            event_type=self.event_type,
            direction=self.direction,
            horizon_days=self.horizon_days,
            p_up=self.p_up,
            confidence=self.confidence,
            magnitude=self.magnitude,
            evidence=evidence,
            uncertainty=self.uncertainty,
            info_sufficiency=self.info_sufficiency,
            needs_more_info=self.needs_more_info,
        )


class EventAnalysis(BaseModel):
    """单条事件的 LLM 结构化输出。

    刻意不提供「预测涨跌幅」字段：精确涨跌幅预测在本项目里既不可校准也无法验证，
    LLM 给出的数字只会制造虚假精度（§8.2）。
    """

    model_config = ConfigDict(extra="forbid")

    event_type: str
    direction: Literal["up", "down", "flat"]
    horizon_days: int = Field(gt=0, le=60)
    p_up: float = Field(ge=0.0, le=1.0, description="方向概率，用于后续校准评估")
    confidence: float = Field(ge=0.0, le=1.0)
    magnitude: Literal["negligible", "small", "medium", "large"] = Field(
        description="效应量级（分档，禁止给出精确百分比）"
    )
    evidence: list[Evidence] = Field(min_length=1)
    uncertainty: list[str] = Field(min_length=1, description="不确定性来源，不得为空")
    info_sufficiency: Literal["sufficient", "insufficient"]
    needs_more_info: list[str] = Field(default_factory=list)

    @field_validator("event_type")
    @classmethod
    def _known_event_type(cls, value: str) -> str:
        if value not in ALLOWED_EVENT_TYPES:
            raise ValueError(
                f"event_type 必须来自分类学，得到 {value!r}。"
                "不允许模型自创事件类别，否则无法聚合与比较。"
            )
        return value

    @model_validator(mode="after")
    def _info_gap_consistency(self) -> "EventAnalysis":
        if self.info_sufficiency == "insufficient" and not self.needs_more_info:
            raise ValueError("判定信息不足时，必须具体说明还缺什么信息")
        if self.info_sufficiency == "sufficient" and self.needs_more_info:
            raise ValueError("判定信息充足时，needs_more_info 必须为空")
        return self
