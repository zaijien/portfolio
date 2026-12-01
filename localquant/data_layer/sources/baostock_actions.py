"""Read candidate corporate actions and cross-check dates with adjustment factors."""

import time

from data_layer.sources.baostock_daily import daily_session
from data_layer.sources.baostock_results import read_complete_rows


def collect_actions(codes: list[str], start: str, end: str) -> dict:
    import baostock

    def read(query, **params):
        response = query(**params)
        try:
            rows = read_complete_rows(response, "公司行为读取")
        except RuntimeError as error:
            return {"error_code": response.error_code if response.error_code != "0" else "incomplete_response",
                    "error": str(error), "fields": response.fields, "rows": []}
        finally:
            time.sleep(1)
        return {"error_code": response.error_code, "error": response.error_msg,
                "fields": response.fields, "rows": rows}

    with daily_session():
        return {code: {
            "dividends": {str(year): read(baostock.query_dividend_data, code=f"sh.{code}", year=str(year),
                                         yearType="operate")
                          for year in range(int(start[:4]), int(end[:4]) + 1)},
            "factors": read(baostock.query_adjust_factor, code=f"sh.{code}", start_date=start, end_date=end),
        } for code in codes}
