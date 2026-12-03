"""客户查重：按企业/个人/政府三类规则判定唯一性。

规则（需求四）：
- 企业：名称精确匹配 或 统一社会信用代码精确匹配（信用代码非空时优先）
- 个人：姓名 + 电话 + 所在地区 组合匹配
- 政府：名称 + 所在地 组合匹配

查重范围覆盖私有客户 + 公共池 + 总经理锁定（全局唯一），不按可见范围过滤。
返回脱敏摘要，避免通过查重接口探测他人客户详情。
"""
import re
import unicodedata

from models import Customer

ENTERPRISE = "enterprise"
INDIVIDUAL = "individual"
GOVERNMENT = "government"

TYPE_LABELS = {
    ENTERPRISE: "企业客户",
    INDIVIDUAL: "个人客户",
    GOVERNMENT: "政府客户",
}

# 名称归一化时忽略的常见公司后缀差异（可配置扩展）
_SUFFIX_EQUIV = [
    (r"有限责任公司$", "有限公司"),
    (r"股份有限公司$", "有限公司"),
]


def normalize_name(name):
    """名称归一化：全角转半角、去首尾空白、压缩内部空白、统一常见后缀。"""
    text = unicodedata.normalize("NFKC", name or "").strip()
    text = re.sub(r"\s+", "", text)
    for pattern, repl in _SUFFIX_EQUIV:
        text = re.sub(pattern, repl, text)
    return text


def normalize_phone(phone):
    return re.sub(r"[\s\-()（）]", "", unicodedata.normalize("NFKC", phone or ""))


def normalize_region(region):
    text = unicodedata.normalize("NFKC", region or "").strip()
    return re.sub(r"[省市县区]$", "", text)  # "邯郸市" 与 "邯郸" 等价


def detect(data, exclude_id=None, limit=20):
    """检测重复客户，返回脱敏摘要列表。

    data 需含 customer_type 及对应判定字段；exclude_id 用于编辑时排除自身。
    """
    ctype = (data.get("customer_type") or "").strip()
    name = normalize_name(data.get("name"))
    if not name and ctype != ENTERPRISE:
        return []
    if not ctype:
        return []

    query = Customer.query
    if exclude_id is not None:
        query = query.filter(Customer.id != exclude_id)

    matches = []
    if ctype == ENTERPRISE:
        code = (data.get("credit_code") or "").strip()
        if code:
            rows = query.filter(Customer.credit_code == code).all()
        else:
            rows = query.all()
        for row in rows:
            if normalize_name(row.name) == name or (code and row.credit_code == code):
                matches.append(row)
    elif ctype == INDIVIDUAL:
        phone = normalize_phone(data.get("phone"))
        region = normalize_region(data.get("region"))
        if not (phone and region):
            return []  # 组合条件不全不判重，避免误伤
        for row in query.all():
            if (normalize_name(row.name) == name
                    and normalize_phone(_phone_of(row)) == phone
                    and normalize_region(row.region) == region):
                matches.append(row)
    elif ctype == GOVERNMENT:
        region = normalize_region(data.get("region"))
        if not region:
            return []
        for row in query.all():
            if normalize_name(row.name) == name and normalize_region(row.region) == region:
                matches.append(row)

    # 脱敏摘要：只回名称、类型、地区、编号，不回联系人/电话/信用代码等
    result = []
    seen = set()
    for row in matches:
        if row.id in seen:
            continue
        seen.add(row.id)
        result.append({
            "id": row.id,
            "customer_no": row.customer_no,
            "name": row.name,
            "type": row.type or "",
            "region": row.region or "",
        })
        if len(result) >= limit:
            break
    return result


def _phone_of(customer):
    """个人客户电话：优先取主联系人电话。"""
    for contact in customer.contacts:
        if contact.phone:
            return contact.phone
    return ""


def is_duplicate(data, exclude_id=None):
    """布尔判断，供保存服务在写库前拦截。"""
    return bool(detect(data, exclude_id=exclude_id, limit=1))
