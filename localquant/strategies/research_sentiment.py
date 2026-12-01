"""Historical sentiment datasets for the development backtester."""

from datetime import date, time
from hashlib import sha256
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from store.timeutil import parse_ts
from strategies.weekly_research import Signal


DatasetMode = Literal["recorded_in_time", "historically_reconstructed"]
DATASET_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
STOCK = re.compile(r"[0-9]{6}")
DEFAULT_DIRECTORY = Path(__file__).resolve().parents[1] / "data" / "processed" / "strategy_sentiment"


class SentimentRow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=160)
    stock_code: str
    session: str
    available_at: str
    score: float = Field(ge=-1, le=1, allow_inf_nan=False)
    sector: str = Field(min_length=1, max_length=120)
    source: str = Field(min_length=1, max_length=1000)
    generated_at: str | None = None

    @model_validator(mode="after")
    def validate_session(self):
        if not STOCK.fullmatch(self.stock_code) or date.fromisoformat(self.session).isoformat() != self.session:
            raise ValueError("情绪记录须包含六位股票代码及 YYYY-MM-DD 交易日期")
        stamp = parse_ts(self.available_at)
        if self.generated_at is not None:
            generated = parse_ts(self.generated_at)
            if generated > stamp or generated.date().isoformat() < self.session or (
                generated.date().isoformat() == self.session and generated.time() <= time(15, 0)
            ):
                raise ValueError("盘后情绪实际生成时间与交易日或可用时间不一致")
        if stamp.date().isoformat() < self.session or (
            stamp.date().isoformat() == self.session and stamp.time() <= time(15, 0)
        ):
            raise ValueError("盘后情绪的可用时间必须晚于对应交易日收盘")
        return self

    def as_signal(self) -> Signal:
        return Signal(self.id, self.stock_code, parse_ts(self.available_at), self.score, self.source)


class SentimentDataset(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    mode: DatasetMode
    rows: list[SentimentRow] = Field(min_length=1, max_length=50_000)

    @model_validator(mode="after")
    def unique_rows(self):
        if len({row.id for row in self.rows}) != len(self.rows):
            raise ValueError("情绪记录编号重复")
        if len({(row.stock_code, row.session) for row in self.rows}) != len(self.rows):
            raise ValueError("同一股票同一交易日只能提供一条板块情绪记录")
        return self


def dataset_path(directory: Path, dataset_id: str) -> Path:
    if not DATASET_ID.fullmatch(dataset_id):
        raise ValueError("情绪数据集编号无效")
    path = directory / f"{dataset_id}.json"
    if path.is_symlink() or not path.resolve().is_relative_to(directory.resolve()):
        raise ValueError("情绪数据集须保存在项目的本地数据集目录")
    return path


def list_datasets(directory: Path) -> list[dict]:
    datasets = []
    for path in sorted(directory.glob("*.json")):
        try:
            source = dataset_path(directory, path.stem)
            dataset = SentimentDataset.model_validate_json(source.read_bytes())
        except (OSError, ValueError):
            continue
        datasets.append({"id": path.stem, "name": dataset.name, "mode": dataset.mode})
    return datasets


def select_sentiment(directory: Path, dataset_id: str, codes: list[str], days: list[str]) -> tuple[list[Signal], dict]:
    path = dataset_path(directory, dataset_id)
    if not path.is_file():
        raise ValueError("找不到选择的情绪数据集")
    raw = path.read_bytes()
    dataset = SentimentDataset.model_validate_json(raw)
    sessions = set(days)
    targets = set(codes)
    by_stock = dict.fromkeys(codes, 0)
    accepted = []
    outside_sessions = too_late = other_stocks = 0
    for row in dataset.rows:
        if row.stock_code not in targets:
            other_stocks += 1
        elif row.session not in sessions:
            outside_sessions += 1
        elif parse_ts(row.available_at).date().isoformat() > days[-1]:
            too_late += 1
        else:
            accepted.append(row)
            by_stock[row.stock_code] += 1
    accepted.sort(key=lambda row: (parse_ts(row.available_at), row.id))
    evidence = {"id": dataset_id, "name": dataset.name, "mode": dataset.mode,
                "sha256": sha256(raw).hexdigest(), "rows_by_stock": by_stock,
                "recorded_times": {row.id: row.generated_at for row in accepted if row.generated_at},
                "other_stocks": other_stocks, "outside_verified_sessions": outside_sessions,
                "after_period": too_late, "rows": [row.model_dump() for row in accepted]}
    return [row.as_signal() for row in accepted], evidence
