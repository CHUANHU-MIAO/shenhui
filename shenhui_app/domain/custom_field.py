"""自定义字段域规则：类型、键生成、选项解析、值校验与格式化。

纯 Python，无数据库/HTTP 依赖。校验口径集中在这里，
表单、导入、详情展示都走同一套，避免"页面能填、导入报错"的两套标准。

P2-14：新增 multi_select / table / image / attachment 四种结构化类型。
结构化值统一序列化成 JSON 文本（写入 CustomFieldValue.value_json）；
旧 5 种类型继续使用 value 列，历史数据不变。
"""
import json
import re
from decimal import Decimal, InvalidOperation

from utils.dateutil_cn import parse_cn_date

FIELD_TYPES = (
    "text", "textarea", "number", "date", "select",
    "multi_select", "table", "image", "attachment",
)
TYPE_LABELS = {
    "text": "单行文本",
    "textarea": "多行文本",
    "number": "数字",
    "date": "日期",
    "select": "下拉单选",
    "multi_select": "多选",
    "table": "明细/表格",
    "image": "图片",
    "attachment": "附件",
}
#: 结构化类型：值存 value_json，value 列只留可读摘要（兼容旧读取方）。
STRUCTURED_TYPES = frozenset({"multi_select", "table", "image", "attachment"})
#: 需要选项的类型（multi_select 复用选项；table 把选项当列名）。
OPTION_TYPES = frozenset({"select", "multi_select", "table"})
#: 附件类字段（图片 / 附件）共用一套 ID 列表口径。
FILE_TYPES = frozenset({"image", "attachment"})
#: 样品快递自定义字段里可按「字段名称 = 钉钉组件名称」从钉钉审批单向同步的类型。
#: 明细/图片/附件是复合结构，钉钉与本地附件模型无法一一对应，只在本地维护。
DINGTALK_SYNC_TYPES = frozenset({
    "text", "textarea", "number", "date", "select", "multi_select",
})
TYPE_HINTS = {
    "text": "单行文本，最多 200 字，存普通文本列。",
    "textarea": "多行文本，最多 2000 字，详情页整行展示。",
    "number": "数字，首页与详情会去掉无意义的小数尾巴。",
    "date": "日期，支持 YYYY-MM-DD 等常见中文写法。",
    "select": "下拉单选：下面每行一个选项，值按普通文本列保存。",
    "multi_select": "多选：下面每行一个选项，值按 JSON 数组存结构化列，可多选。",
    "table": "明细/表格：下面每行一个列名，值按 JSON 行数组存结构化列。",
    "image": "图片：按业务记录权限上传/预览，值保存附件 ID 列表。",
    "attachment": "附件：按业务记录权限上传/下载，值保存附件 ID 列表。",
}
MAX_LIST_COLUMNS = 3          # 列表页最多追加几列，再多就回到详情页看
MAX_TEXT = 200
MAX_TEXTAREA = 2000
MAX_OPTIONS = 50
MAX_TABLE_ROWS = 50
MAX_FILE_ITEMS = 20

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


def next_key_label_type(field_type):
    """给定义页回显用的类型标签，未知类型不抛错。"""
    return TYPE_LABELS.get(field_type, field_type)


def _normalize_definition(field_type, options_text):
    """校验字段类型与选项；返回 (规范类型, 选项列表)。"""
    ftype = normalize_type(field_type)
    options = parse_options(options_text) if ftype in OPTION_TYPES else []
    if ftype in OPTION_TYPES and not options:
        kind = "列名" if ftype == "table" else "选项"
        raise FieldError(f"「{TYPE_LABELS[ftype]}」至少填写一行{kind}")
    return ftype, options


def _json_load(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _as_text_list(raw):
    """把表单里的多值/JSON 数组/分隔符文本统一成字符串列表。"""
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = "" if raw is None else str(raw).strip()
    parsed = _json_load(text)
    if isinstance(parsed, list):
        return [str(x).strip() for x in parsed if str(x).strip()]
    return [x.strip() for x in _OPTION_SPLIT.split(text) if x.strip()]


def _attachment_ids(raw):
    """图片/附件值：只收正整数附件 ID（去空去重保序）。"""
    ids = []
    for item in _as_text_list(raw):
        if not item.isdigit() or int(item) <= 0:
            raise FieldError("图片/附件字段的值必须是附件 ID")
        value = int(item)
        if value not in ids:
            ids.append(value)
    return ids


def next_key(existing_keys):
    """生成 cf_0001 形式的字段键（保持旧口径，便于排错与人工核对）。"""
    biggest = 0
    for key in existing_keys:
        if not key or not key.startswith("cf_"):
            continue
        tail = key[3:]
        if tail.isdigit():
            biggest = max(biggest, int(tail))
    return f"cf_{biggest + 1:04d}"


def validate_definition(label, field_type, options_text):
    """校验字段定义，返回 (label, 规范类型, 选项列表)。"""
    label = (label or "").strip()
    if not label:
        raise FieldError("字段名称必填")
    if len(label) > 30:
        raise FieldError("字段名称不要超过 30 个字")
    if any(ch in label for ch in "\r\n\t"):
        raise FieldError("字段名称不能换行或带制表符")
    ftype, options = _normalize_definition(field_type, options_text)
    return label, ftype, options


def _validate_structured(field, ftype, raw, label):
    """结构化值校验：返回存入 value_json 的 JSON 文本。"""
    if ftype == "multi_select":
        items = list(dict.fromkeys(_as_text_list(raw)))
        options = list(getattr(field, "options", []) or [])
        if options:
            bad = [x for x in items if x not in options]
            if bad:
                raise FieldError(f"「{label}」只能从选项中选择：{'、'.join(bad)}")
        if len(items) > MAX_OPTIONS:
            raise FieldError(f"「{label}」最多选择 {MAX_OPTIONS} 项")
        if getattr(field, "required", False) and not items:
            raise FieldError(f"「{label}」为必填")
        return json.dumps(items, ensure_ascii=False, separators=(",", ":"))

    if ftype == "table":
        text = "" if raw is None else str(raw).strip()
        data = _json_load(text)
        if data is None and raw not in (None, ""):
            data = None
        if not isinstance(data, list):
            raise FieldError(f"「{label}」明细必须是 JSON 行数组")
        rows = []
        for entry in data:
            if not isinstance(entry, dict):
                raise FieldError(f"「{label}」明细每行必须是「列名:值」对象")
            clean = {}
            for key, value in entry.items():
                col = str(key).strip()[:30]
                val = "" if value is None else str(value).strip()
                if len(val) > MAX_TEXTAREA:
                    raise FieldError(f"「{label}」单元格不能超过 {MAX_TEXTAREA} 字")
                if col:
                    clean[col] = val
            if clean:
                rows.append(clean)
        if len(rows) > MAX_TABLE_ROWS:
            raise FieldError(f"「{label}」明细最多 {MAX_TABLE_ROWS} 行")
        if getattr(field, "required", False) and not rows:
            raise FieldError(f"「{label}」为必填")
        return json.dumps(rows, ensure_ascii=False, separators=(",", ":"))

    # image / attachment：值为附件 ID 列表，真正的上传下载走 attachments 端点。
    ids = _attachment_ids(raw)
    if len(ids) > MAX_FILE_ITEMS:
        raise FieldError(f"「{label}」最多关联 {MAX_FILE_ITEMS} 个附件")
    if getattr(field, "required", False) and not ids:
        raise FieldError(f"「{label}」为必填")
    return json.dumps(ids, separators=(",", ":"))


def validate_value(field, value):
    """按定义校验一个值；返回存库文本（结构化类型返回 JSON 文本）。"""
    ftype = normalize_type(getattr(field, "field_type", field))
    label = getattr(field, "label", str(field))
    if ftype in STRUCTURED_TYPES:
        return _validate_structured(field, ftype, value, label)

    text = "" if value is None else str(value).strip()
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


def parse_structured(field, raw):
    """把 value_json（或旧 value 兜底）解析成 Python 对象，坏数据返回 None。"""
    ftype = normalize_type(getattr(field, "field_type", field))
    if ftype not in STRUCTURED_TYPES:
        return None
    text = raw if isinstance(raw, str) else (
        json.dumps(raw, ensure_ascii=False) if raw not in (None, "", [], {}) else "")
    data = _json_load(text)
    if isinstance(data, list):
        return data
    if ftype == "multi_select" and text:
        # 历史纯文本兜底：按统一分隔符切成多选项
        return [x.strip() for x in _OPTION_SPLIT.split(text) if x.strip()]
    return None


def display_structured(field, data):
    """结构化值的纯文本展示（列表/导出/纯文本详情用），不做 HTML。"""
    if not data:
        return ""
    ftype = normalize_type(getattr(field, "field_type", field))
    if ftype == "multi_select":
        return "、".join(str(x) for x in data)
    if ftype == "table":
        parts = []
        for row in data[:5]:
            if isinstance(row, dict):
                parts.append("，".join(f"{k}:{v}" for k, v in row.items()))
        tail = f"…共 {len(data)} 行" if len(data) > 5 else ""
        return "；".join(parts) + tail
    if ftype in FILE_TYPES:
        return "、".join(f"#{x}" for x in data)
    return str(data)


def display_value(field, value, value_json=None):
    """详情/列表展示用：结构化类型读 JSON 列，旧类型读 value 列。"""
    ftype = normalize_type(getattr(field, "field_type", field))
    if ftype in STRUCTURED_TYPES:
        raw = value_json if value_json not in (None, "") else value
        return display_structured(field, parse_structured(field, raw))
    if value is None or value == "":
        return ""
    if ftype == "number":
        try:
            num = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return str(value)
        return str(num.to_integral_value()) if num == num.to_integral_value() else str(num)
    return str(value)
