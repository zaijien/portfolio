"""Read an SDK response while detecting an incomplete page transition."""


def read_complete_rows(result, description: str) -> list[dict]:
    from baostock.common.contants import BAOSTOCK_PER_PAGE_COUNT

    rows = []
    while result.error_code == "0":
        page_number = result.cur_page_num
        exhausted = (len(result.data) == BAOSTOCK_PER_PAGE_COUNT
                     and result.cur_row_num == len(result.data))
        has_row = result.next()
        if exhausted and result.error_code == "0" and result.cur_page_num == page_number:
            raise RuntimeError(f"BaoStock {description}分页未能确认完整，停止使用部分应答")
        if not has_row:
            break
        rows.append(dict(zip(result.fields, result.get_row_data(), strict=True)))
    if result.error_code != "0":
        raise RuntimeError(f"BaoStock {description}失败：{result.error_code} {result.error_msg}")
    return rows
