"""主数据域规则：合同对方主体的角色判定、名称归一、完备度、签约快照。

纯 Python，不碰数据库/HTTP。三个概念在这里收口：
- 角色：销售合同的对方是客户，采购合同的对方是供应商（唯一真相）
- 匹配：名称归一后判等/包含，供 OCR 与导入自动关联主数据
- 完备度：主数据缺哪些字段，供首页待办提醒补全
"""
import json
import re
import unicodedata
from datetime import datetime

PARTY_CUSTOMER = "customer"
PARTY_SUPPLIER = "supplier"

ROLE_LABELS = {PARTY_CUSTOMER: "客户", PARTY_SUPPLIER: "供应商"}

# 合同类型 → 对方主体角色。类型来自字典 contract_type（销售合同 / 采购合同）
CONTRACT_TYPE_ROLE = {
    "销售合同": PARTY_CUSTOMER,
    "采购合同": PARTY_SUPPLIER,
}

# 主数据完备度口径：缺任意一项即进入首页"待补全"待办
REQUIRED_FIELDS = {
    PARTY_CUSTOMER: [
        ("credit_code", "统一社会信用代码"),
        ("region", "地区"),
        ("address", "地址"),
    ],
    PARTY_SUPPLIER: [
        ("credit_code", "统一社会信用代码"),
        ("region", "地区"),
        ("contact", "联系人"),
        ("phone", "联系电话"),
        ("address", "地址"),
    ],
}

# 签约快照字段：合同冻结的是这几个值，不含客户等级、跟进等会变的经营属性
SNAPSHOT_FIELDS = ("name", "credit_code", "address", "contact", "phone", "region")


def party_role(contract_type):
    """合同类型 → 对方主体角色；非标准类型返回 None。"""
    return CONTRACT_TYPE_ROLE.get((contract_type or "").strip())


def role_label(role):
    return ROLE_LABELS.get(role, "")


def party_of(contract):
    """取合同关联的对方主体对象，返回 (role, obj)；未关联返回 (None, None)。"""
    if contract is None:
        return None, None
    if getattr(contract, "supplier_id", None) and contract.supplier is not None:
        return PARTY_SUPPLIER, contract.supplier
    if getattr(contract, "customer_id", None) and contract.customer is not None:
        return PARTY_CUSTOMER, contract.customer
    return None, None


def party_display_name(contract):
    """列表/导出用的对方单位名称：优先主数据现名，其次合同文本写法。"""
    _role, party = party_of(contract)
    if party is not None:
        return party.name
    return contract.counterparty or ""


def name_key(name):
    """名称归一：全角转半角、去掉所有空白与常见标点，用于匹配而非判等。"""
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = re.sub(r"[\s\u3000]+", "", text)
    return text.strip("，,。.;；、")


def split_party_names(text):
    """对方单位可能写了多个签约方（OCR 用中文逗号连接），拆成名称列表。"""
    parts = re.split(r"[，,、;；\n]+", str(text or ""))
    return [p.strip() for p in parts if p.strip()]


def same_party_name(left, right):
    """两个名称是否指向同一主体：归一后相等，或较长一方包含另一方（长度≥6）。"""
    a, b = name_key(left), name_key(right)
    if not a or not b:
        return False
    if a == b:
        return True
    longer, shorter = (a, b) if len(a) >= len(b) else (b, a)
    return len(shorter) >= 6 and shorter in longer


def _has_contact(party):
    if getattr(party, "contact", None):
        return True
    contacts = getattr(party, "contacts", None)
    return bool(contacts)


def missing_fields(role, party):
    """返回缺失项的字段名列表（按 REQUIRED_FIELDS 顺序）。"""
    if party is None:
        return [field for field, _label in REQUIRED_FIELDS.get(role, [])]
    missing = [
        field for field, _label in REQUIRED_FIELDS.get(role, [])
        if not getattr(party, field, None)
    ]
    if role == PARTY_CUSTOMER and not _has_contact(party):
        missing.append("contact")
    return missing


def missing_labels(role, party):
    labels = dict(REQUIRED_FIELDS.get(role, []))
    labels.setdefault("contact", "联系人")
    return [labels.get(field, field) for field in missing_fields(role, party)]


def is_complete(role, party):
    return not missing_fields(role, party)


def build_snapshot(role, party, now=None):
    """签约快照：只冻结身份类字段，签完即与主数据解耦。"""
    if party is None:
        return None
    captured = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    data = {"role": role, "captured_at": captured}
    for field in SNAPSHOT_FIELDS:
        data[field] = getattr(party, field, "") or ""
    return data


def dump_snapshot(snapshot):
    if not snapshot:
        return None
    return json.dumps(snapshot, ensure_ascii=False)


def load_snapshot(text):
    if not text:
        return {}
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def snapshot_differs(contract):
    """合同快照与主数据现名/信用代码是否已不一致。"""
    snapshot = load_snapshot(getattr(contract, "party_snapshot", None))
    if not snapshot:
        return False
    _role, party = party_of(contract)
    if party is None:
        return False
    return bool(
        name_key(snapshot.get("name")) != name_key(party.name)
        or (snapshot.get("credit_code") or "") != (party.credit_code or "")
    )
