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

# ---------------------------------------------------------------- 名称归一规则
#
# V1.3 表7-1：企业名称「**去除括号、空格、后缀（有限公司、集团）**后精确比对」；
# §7.3：名称标准化在入库前完成、写入标准名称字段并建索引，查重直接命中索引。
# 所以 std_name 的口径就是查重口径，两处只能有这一个函数。
#
# 规则参数不写死在函数体里（AGENTS §2.7 配置优先）：
#   * 模块级默认值如下；
#   * 运行期读系统设置 NAME_SUFFIXES_SETTING / NAME_STRIP_BRACKETS_SETTING；
#   * 迁移（0005）用同一个 resolve_name_rules 从 settings 表解析规则后按
#     name_key_with 重算，保证"同一份规则 + 同一份 Python 实现"（D15 的教训）。
DEFAULT_NAME_SUFFIXES = (
    "股份有限公司",
    "有限责任公司",
    "集团有限公司",
    "有限公司",
    "集团",
    "公司",
)
DEFAULT_STRIP_BRACKETS = True

# 后缀只从**末尾**剥，且剥完必须还剩字符（否则「集团有限公司」会被剥成空串，
# 让所有纯后缀名互相判重）。清单按长度降序匹配，避免「有限公司」先把
# 「有限责任公司」截成「责任」。
NAME_SUFFIXES_SETTING = "crm_dup_name_suffixes"
NAME_STRIP_BRACKETS_SETTING = "crm_dup_strip_brackets"

# 括号：只去括号**字符**，保留括号内文字。这是刻意的取舍——
# 把「中建八局（北京）分公司」与「中建八局（上海）分公司」压成同一个键会把
# 两个不同法人主体误判为同一家（过度收窄）；而表7-1 要的
#「申辉（集团）有限公司」≡「申辉集团」靠去后缀已经等价，不需要吃掉括号内容。
BRACKET_CHARS = "（）()【】[]〔〕〈〉《》「」『』｛｝{}"
# 与旧口径一致的边缘标点集（中间标点保留）
EDGE_PUNCT = "，,。.;；、"

# 规则解析缓存：按「设置原文」缓存，改设置即换键，不需要重启进程
_NAME_RULES_CACHE = {}


def _as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on", "是")


def _normalize_rules(suffixes, strip_brackets):
    """规则参数归一：后缀去重并按长度降序；None/空串表示取模块默认值。

    "空串 = 默认"是刻意的 fail-safe：设置页里把后缀清单清空应当恢复默认清单，
    而不是静默取消后缀归一（那会让「申辉有限公司」与「申辉集团」不再判重）。
    """
    if suffixes is None:
        items = DEFAULT_NAME_SUFFIXES
    elif isinstance(suffixes, str):
        items = tuple(
            token for token in re.split(r"[,，;；\s]+", suffixes) if token
        )
        if not items:
            items = DEFAULT_NAME_SUFFIXES
    else:
        items = tuple(str(token).strip() for token in suffixes if str(token).strip())
        if not items:
            items = DEFAULT_NAME_SUFFIXES
    items = tuple(sorted(set(items), key=len, reverse=True))
    strip = DEFAULT_STRIP_BRACKETS if strip_brackets is None \
        else _as_bool(strip_brackets)
    return {"suffixes": items, "strip_brackets": strip}


def resolve_name_rules(suffixes=None, strip_brackets=None):
    """把「后缀清单 / 是否去括号」的原始配置解析成规则字典（迁移与运行期共用）。"""
    return _normalize_rules(suffixes, strip_brackets)


def _setting(key, default=None):
    """读系统设置；无应用上下文 / 尚未装配 models 时回退默认值。

    领域层不把「读配置」当成必答项：纯函数调用（单测、脚本、迁移探测）必须在
    没有 Flask 上下文时也给出确定结果，所以这里对取配置失败一律回退默认值。
    """
    try:
        from models import get_setting

        return get_setting(key, default)
    except Exception:  # noqa: BLE001 —— 配置不可用不是错误，回退默认
        return default


def effective_name_rules():
    """当前生效的名称归一规则（后缀清单 + 是否去括号）。

    0005 的回填/回滚不复用本函数（迁移进程里没有请求上下文），而是在同一个
    ``resolve_name_rules`` 上算规则，保证"同一份规则、同一份 Python 实现"。
    """
    raw_suffixes = _setting(NAME_SUFFIXES_SETTING, None)
    raw_strip = _setting(NAME_STRIP_BRACKETS_SETTING, None)
    cache_key = (raw_suffixes, raw_strip)
    cached = _NAME_RULES_CACHE.get(cache_key)
    if cached is None:
        cached = _normalize_rules(
            raw_suffixes, None if raw_strip is None else raw_strip)
        _NAME_RULES_CACHE[cache_key] = cached
    return cached


def strip_name_brackets(text):
    """去括号字符（保留括号内文字）。"""
    return "".join(ch for ch in text if ch not in BRACKET_CHARS)


def strip_name_suffixes(text, suffixes):
    """从末尾反复剥后缀，直到没有可剥或剥完为空。"""
    if not suffixes:
        return text
    result = text
    changed = True
    while changed and result:
        changed = False
        for suffix in suffixes:  # 已按长度降序
            if result.endswith(suffix) and len(result) > len(suffix):
                result = result[:-len(suffix)]
                changed = True
                break
    return result


def name_key_with(name, suffixes=(), strip_brackets=False):
    """按显式规则归一名称（0005 回滚要用 pre-0005 口径：两个默认参数即旧口径）。"""
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = re.sub(r"[\s\u3000]+", "", text).strip(EDGE_PUNCT)
    if strip_brackets:
        cleaned = strip_name_brackets(text)
        if cleaned:
            text = cleaned
    return strip_name_suffixes(text, suffixes).strip(EDGE_PUNCT)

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
    """名称归一（V1.3 表7-1）：NFKC → 去空白 → 去边缘标点 → 去括号字符 → 去后缀。

    举例（默认规则）：
    ``申辉有限公司`` / ``申辉集团`` / ``申辉（集团）有限公司`` → ``申辉``（判重）；
    ``河北申辉`` / ``河北申辉有限公司`` → ``河北申辉``（判重）；
    ``申辉`` / ``申辉科技`` → ``申辉`` / ``申辉科技``（**不**判重，防过度收窄）；
    ``上海（集团）公司`` → ``上海``（括号字符去掉后按后缀剥离，不产生怪异结果）。

    这是 std_name 的唯一口径：模型（before_insert/before_update）、0002/0005
    回填、查重都调用本函数。注意 Python 的 ``\\s`` 覆盖 Unicode 空白
    （U+001C–U+001F、U+0085、U+1680、U+2028、U+2029、U+00A0、U+3000 等），
    而 PostgreSQL 在 C locale 下的 ``[[:space:]]`` 只认 ASCII；因此迁移里
    禁止再用 SQL 复刻（0005 的回填同样走 Python）。
    """
    rules = effective_name_rules()
    return name_key_with(name, rules["suffixes"], rules["strip_brackets"])


def tax_no_key(value):
    """税号归一：去首尾空白后转大写，空值统一为 None。

    这是 tax_no 的唯一口径：模型双写钩子与 Alembic 回填都调用本函数。
    Python 的 ``str.strip()``/``str.upper()`` 是 Unicode 语义（例如 ``ß`` →
    ``SS``），而 PostgreSQL 在 C locale 下 ``upper('ß')`` 保持不变，二者
    不等价，所以迁移里禁止再用 SQL 复刻。
    """
    return (value or "").strip().upper() or None


def apply_customer_tax_rules(data, customer_type=None):
    """按客户类型收敛统一社会信用代码/纳税人识别号输入。

    * 企业：只录 ``credit_code``，``tax_no`` 由同一归一函数自动派生；
      调用方塞进来的 ``tax_no`` 一律忽略（服务端强制，前端只读只是提示）。
    * 个人：不登记这两项，传入值一律忽略；存量差异不主动清空。
    * 政府/事业单位及其他：保持既有口径，存量差异保留并提示人工核对。

    ``tax_no`` 用空串而不是 ``None``：编辑路径会保留显式空串，交给模型钩子
    归一到 ``None``，避免信用代码清空后旧税号被钩子从历史值复活。
    """
    ctype = (customer_type or "").strip()
    ctype = {
        "企业": "enterprise", "enterprise": "enterprise",
        "个人": "individual", "individual": "individual",
        "政府": "government", "政府/事业单位": "government",
        "government": "government",
    }.get(ctype, ctype)
    if ctype == "enterprise":
        code = (data.get("credit_code") or "").strip()
        data["credit_code"] = code
        # 税号自动生成（只读口径）：有信用代码时一律以派生值覆盖表单输入；
        # 信用代码缺省时保留传入税号——存量企业可能只有税号（导入/历史数据），
        # 清空会破坏按税号查重与存量兼容（与政府/事业单位保留口径同理）。
        derived = tax_no_key(code)
        if derived:
            data["tax_no"] = derived
    elif ctype == "individual":
        data.pop("credit_code", None)
        data.pop("tax_no", None)
    return data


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
