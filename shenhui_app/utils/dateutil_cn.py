"""日期解析：兼容中文日期、常见分隔符与 Excel 序列号。
历史项目里 Excel 日期解析出过错，这里统一走一个入口。
"""
import re
from datetime import date, datetime

from openpyxl.utils.datetime import from_excel


def parse_cn_date(value, strict=False):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 20000 <= float(value) <= 80000:
            try:
                converted = from_excel(float(value))
                return converted.date() if isinstance(converted, datetime) else converted
            except Exception:
                pass
        if strict:
            raise ValueError(f"无法识别的日期序列号：{value}")
        return None

    text = str(value).strip()
    if not text:
        return None
    text = text.replace("年", "-").replace("月", "-").replace("日", "")
    text = text.replace("/", "-").replace(".", "-").replace("\\", "-")
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"-{2,}", "-", text).strip("-")

    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    if strict:
        raise ValueError(f"无法识别的日期：{value}")
    return None


def fmt_date(value):
    return value.strftime("%Y-%m-%d") if isinstance(value, (date, datetime)) else ""
