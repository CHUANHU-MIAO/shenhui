"""自定义字段域规则：类型、键生成、选项解析、值校验与格式化。

纯 Python，无数据库/HTTP 依赖。校验口径集中在这里，
表单、导入、详情展示都走同一套，避免"页面能填、导入报错"的两套标准。
"""
import re
from decimal import Decimal, InvalidOperation

from utils.dateutil_cn import parse_cn_date

FIELD_TYPES = ("text", "textarea", "number", "date", "select")
TYPE_LABELS = {
    "text": "单行文本",
    "textarea": "多行文本",
    "number": "数字",
    "date": "日期",
    "select": "下拉单选",
}
MAX_LIST_COLUMNS = 3          # 列表页最多追加几列，再多就回到详情页看
MAX_TEXT = 200
MAX_TEXTAREA = 2000
MAX_OPTIONS = 50

_OPTION_SPLIT = re.compile(r"[,\n，、;；]")


class FieldError(Exception):
    """字段定义或取值不合法，携带给用户的提示。"""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def normalize_type(value):
    value = (value or "").strip().lower()
    return value if value in FIELD_TYPES else "text"


def parse_options(text):
    """把「一行一个 / 逗号分隔」的选项文本切成列表，去空去重保序。"""
    out, seen = [], set()
    for raw in _OPTION_SPLIT.split(text or ""):
        item = raw.strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out[:MAX_OPTIONS]


def next_key(existing_keys):
    """生成 cf_0001 形式的稳定键（不随机，便于排错与人工核对）。"""
    biggest = 0
    for key in existing_keys:
        if not key or not key.startswith("cf_"):
            continue
        tail = key[3:]
        if tail.isdigit():
            biggest = max(biggest, int(tail))
    return f"cf_{biggest + 1:04d}"


def validate_definition(label, field_type, options_text):
    """校验字段定义，返回 (label, 类型, 选项列表)。"""
    label = (label or "").strip()
    if not label:
        raise FieldError("字段名称必填")
    if len(label) > 30:
        raise FieldError("字段名称不要超过 30 个字")
    if any(ch in label for ch in "\r\n\t"):
        raise FieldError("字段名称不能换行或带制表符")
    field_type = normalize_type(field_type)
    options = parse_options(options_text) if field_type == "select" else []
    if field_type == "select" and not options:
        raise FieldError("下拉单选至少给一个选项")
    return label, field_type, options


def validate_value(field, raw):
    """按字段类型清洗并校验一个值，返回可入库的字符串（空值返回 ""）。

    field 需要具备 field_type / required / label / options 四个属性。
    校验失败抛 FieldError，提示里带上字段名，用户一眼知道改哪一格。
    """
    label = getattr(field, "label", "字段")
    ftype = normalize_type(getattr(field, "field_type", "text"))
    text = "" if raw is None else str(raw).strip()

    if not text:
        if getattr(field, "required", False):
            raise FieldError(f"「{label}」为必填")
        return ""

    if ftype in ("text", "textarea"):
        limit = MAX_TEXT if ftype == "text" else MAX_TEXTAREA
        if len(text) > limit:
            raise FieldError(f"「{label}」最多 {limit} 个字")
        return text

    if ftype == "number":
        try:
            num = Decimal(text.replace(",", "").replace("，", ""))
        except (InvalidOperation, ValueError):
            raise FieldError(f"「{label}」应为数字")
        if num != num.to_integral_value():
            return str(num.normalize())
        return str(num.to_integral_value())

    if ftype == "date":
        parsed = parse_cn_date(text)
        if parsed is None:
            raise FieldError(f"「{label}」日期无法识别，请写成 2026-03-01 这样的格式")
        return parsed.isoformat()

    if ftype == "select":
        options = list(getattr(field, "options", []) or [])
        if options and text not in options:
            raise FieldError(f"「{label}」只能从选项中选择")
        return text

    return text


def display_value(field, value):
    """详情/列表展示用：数字去掉无意义的小数尾巴，空值给空串。"""
    if value is None or value == "":
        return ""
    ftype = normalize_type(getattr(field, "field_type", "text"))
    if ftype == "number":
        try:
            num = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return str(value)
        return str(num.to_integral_value()) if num == num.to_integral_value() else str(num)
    return str(value)
