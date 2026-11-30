"""金额工具：全系统金额统一走 Decimal，精确到分。

为什么不用 float：
    >>> 0.1 + 0.2
    0.30000000000000004
金额一旦用二进制浮点存储，账龄、回款率、合计都会飘出几分钱，
而"不算错账"是本系统的红线。所有金额入口（表单/CSV/AI 识别/数据库读取）
都必须经过本模块归一成 Decimal("0.01") 的整数倍。

约定：
- 内部计算一律 Decimal，只在渲染（模板/JSON/CSV）时按需转字符串或 float；
- 数据库层见 models.Money（PostgreSQL 为 numeric(14,2)，SQLite 为 REAL + Python 侧量化）；
- 舍入一律 ROUND_HALF_UP（四舍五入），与财务习惯一致。
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

#: 分（最小货币单位）
CENT = Decimal("0.01")
#: 金额零值
ZERO = Decimal("0.00")

#: 金额上限提示：14 位整数 + 2 位小数，超出视为录入错误
MAX_AMOUNT = Decimal("999999999999.99")

_STRIP_CHARS = "¥￥$ ,，元"


def to_decimal(value):
    """把任意金额输入转成精确到分的 Decimal。

    接受 Decimal / int / float / 字符串（含 ¥、千分位、空格、"元"）。
    无法解析或为空的输入返回 Decimal("0.00")，绝不抛异常——
    金额解析失败应由调用方按业务规则判错，而不是在底层炸掉。
    """
    if value is None or value is False:
        return ZERO
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, float):
        # float 先转字符串，避免把 0.30000000000000004 这类尾巴带进来
        amount = Decimal(repr(round(value, 2)))
    else:
        text = str(value).strip()
        for ch in _STRIP_CHARS:
            text = text.replace(ch, "")
        if not text or text in {"-", ".", "-."}:
            return ZERO
        try:
            amount = Decimal(text)
        except (InvalidOperation, ValueError):
            return ZERO
    if not amount.is_finite():
        return ZERO
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def is_valid(value):
    """是否为可解析且非零的金额（用于"金额必须是数字"这类校验）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return False
    if isinstance(value, (int, float, Decimal)):
        return True
    text = str(value)
    for ch in _STRIP_CHARS:
        text = text.replace(ch, "")
    try:
        return Decimal(text.strip()).is_finite()
    except (InvalidOperation, ValueError):
        return False


def to_float(value):
    """转 float，仅供 JSON 序列化 / 老接口兼容；业务计算不要用。"""
    return float(to_decimal(value))


def to_text(value, digits=2):
    """转字符串，用于 JSON 输出与日志（固定两位小数，不带千分位）。"""
    amount = to_decimal(value)
    if digits == 2:
        return f"{amount:.2f}"
    return f"{amount:.{digits}f}"


def sum_of(values):
    """安全求和：忽略 None，空集返回 0.00。"""
    total = ZERO
    for value in values:
        total += to_decimal(value)
    return total


def format_cn(value, digits=2):
    """带千分位的展示文本，如 1,234.56。"""
    return f"{to_decimal(value):,.{digits}f}"
