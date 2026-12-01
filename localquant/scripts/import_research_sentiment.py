"""Validate and register a local historical sentiment dataset."""

import argparse
from pathlib import Path

from agents.strategy_research import save_report
from strategies.research_sentiment import DEFAULT_DIRECTORY, SentimentDataset, dataset_path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset_id")
    parser.add_argument("input", type=Path)
    parser.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    args = parser.parse_args(argv)
    try:
        dataset = SentimentDataset.model_validate_json(args.input.read_bytes())
        target = dataset_path(args.directory, args.dataset_id)
        save_report(target, dataset.model_dump())
    except FileExistsError:
        parser.error("该数据集编号已登记，修订数据请使用新编号")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
