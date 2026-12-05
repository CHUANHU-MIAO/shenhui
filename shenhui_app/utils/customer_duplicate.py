"""客户查重：按 V1.3 §7 口径判定重复（表7-1 五行维度，两级处置）。

统一口径（A3 / D29）
--------------------
- 名称归一的唯一口径是 ``domain.masterdata.name_key``（NFKC → 去空白/标点 →
  去括号字符 → 去后缀，即表7-1 的「去除括号、空格、后缀后精确比对」）。
  模型 ``std_name`` 钩子、``0002``/``0005`` 回填、本模块共用它，因此
  **查重直接命中 ``std_name`` 索引，不做全表模糊匹配**（§7.3）。
- 税号归一的唯一口径是 ``domain.masterdata.tax_no_key``（模型 ``tax_no`` 同源）。
- 比对字段是 ``std_name`` / ``tax_no``，不再比对旧 ``name`` / ``credit_code``。

两级处置（表7-1 + §7.1）
------------------------
``detect()`` 返回 :class:`DuplicateResult`：它本身是 **blockers 列表**（保持
一维列表时代的向后兼容），另有 ``.warnings``：

- blockers（阻断新增，不可用关系说明放行）：
  * 企业税号命中（税号唯一性最高，直接拒绝并给出客户编号）；
  * 企业名称归一后命中；
  * 公共池与**已删除**档案的名称/税号命中（D33：提示认领或申请恢复）。
- warnings（提示确认，需填主体关系说明，R4-3）：
  * 联系电话标准化后精确命中（D30：企业也参与，不只个人）；
  * 企业地址三元组相似度 ≥ 阈值（D31，§7.3 指定 trigram + 候选集收窄）。

D33 说明：唯一索引是 ``is_deleted = false`` 的**部分**索引，所以「已删除也参与
阻断」只能靠本层兜住；``_dedup_query``（唯一性口径，含已删除）与
``_active_query``（可编辑/可引用口径，排除已删除）是两个显式不同的查询用途，
不要互相替换。

配置化（§7.3 第四点 + AGENTS §2.7）
-----------------------------------
阈值、是否阻断、后缀清单全读系统设置（``crm_dup_*``），函数体里没有规则参数：

============================  ==========================================
设置键                        作用 / 默认
============================  ==========================================
crm_dup_name_suffixes         后缀清单，默认见 masterdata.DEFAULT_NAME_SUFFIXES
crm_dup_strip_brackets        是否去括号字符，默认 1
crm_dup_block_name            名称命中是否阻断，默认 1（0 = 降级为提示）
crm_dup_block_tax_no          税号命中是否阻断，默认 1
crm_dup_block_pool_deleted    公共池/已删除命中是否阻断，默认 1
crm_dup_address_threshold     地址相似度阈值，默认 0.70
crm_dup_scan_limit            相似度候选集上限（防大表全扫），默认 200
crm_dup_relation_note_required 相似命中是否强制填主体关系说明，默认 1
============================  ==========================================
"""
import re
import unicodedata

from domain.masterdata import name_key, tax_no_key
from models import Customer

ENTERPRISE = "enterprise"
INDIVIDUAL = "individual"
GOVERNMENT = "government"

TYPE_LABELS = {
    ENTERPRISE: "企业客户",
    INDIVIDUAL: "个人客户",
    GOVERNMENT: "政府客户",
}

# 表7-1 五行的机器可读维度名 → 人可读标签（模板与提示共用，禁止散落字面量）
DIM_TAX_NO = "tax_no"
DIM_NAME = "name"
DIM_NAME_REGION = "name_region"
DIM_NAME_PHONE_REGION = "name_phone_region"
DIM_PHONE = "phone"
DIM_ADDRESS = "address"
DIM_POOL_OR_DELETED = "pool_or_deleted"

DIMENSION_LABELS = {
    DIM_TAX_NO: "企业税号",
    DIM_NAME: "企业名称（归一后）",
    DIM_NAME_REGION: "名称 + 地区",
    DIM_NAME_PHONE_REGION: "名称 + 电话 + 地区",
    DIM_PHONE: "联系电话",
    DIM_ADDRESS: "企业地址相似度",
    DIM_POOL_OR_DELETED: "公共池 / 已删除档案",
}

BLOCKER_DIMENSIONS = (DIM_TAX_NO, DIM_NAME, DIM_NAME_REGION, DIM_NAME_PHONE_REGION)

# 旧字典值（客户类型）→ CRM 三类。唯一定义点：build_customer 与 detect 都走这里。
# 空类型返回空串；其余无法识别的历史自由值按企业处理（唯一索引与分类无关）。
_TYPE_TO_CUSTOMER_TYPE = {
    "企业": ENTERPRISE,
    "个人": INDIVIDUAL,
    "政府/事业单位": GOVERNMENT,
    "政府": GOVERNMENT,
}

# ---------------------------------------------------------------- 配置项
SETTING_SUFFIXES = "crm_dup_name_suffixes"
SETTING_STRIP_BRACKETS = "crm_dup_strip_brackets"
SETTING_BLOCK_NAME = "crm_dup_block_name"
SETTING_BLOCK_TAX_NO = "crm_dup_block_tax_no"
SETTING_BLOCK_POOL_DELETED = "crm_dup_block_pool_deleted"
SETTING_ADDRESS_THRESHOLD = "crm_dup_address_threshold"
SETTING_SCAN_LIMIT = "crm_dup_scan_limit"
SETTING_RELATION_NOTE_REQUIRED = "crm_dup_relation_note_required"

# 地址相似度默认阈值：实测口径（Jaccard on trigrams，与 pg_trgm 同式）——
#   「…建设大街1号」vs「…建设大街1号院」= 0.83（同一地址，应提示）
#   「…建设大街1号」vs「…建设大街2号」  = 0.68（同街道不同门牌，不该提示）
# 取 0.70：能拦住"同一地址的细微写法差异"，又不把整条街的门牌都算成疑似重复。
# 这是提示级阈值（只列候选、仍需关系说明），可由系统设置覆盖（§7.3）。
DEFAULT_ADDRESS_THRESHOLD = 0.70
DEFAULT_SCAN_LIMIT = 200

# 提交键：主体关系说明（R4-3）与电话（表单没有电话列时可由导入/接口/认领传入）
RELATION_NOTE_FIELD = "relation_note"
PHONE_FIELDS = ("phone", "contact_phone", "tel", "mobile")


def _setting(key, default=None):
    try:
        from models import get_setting

        return get_setting(key, default)
    except Exception:  # noqa: BLE001 —— 配置不可用不是错误，回退默认
        return default


def _flag(key, default=True):
    raw = _setting(key, None)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "是")


def block_enabled(dimension):
    """某维度命中是否阻断（§7.3「是否阻断可在配置中调整」）。"""
    if dimension == DIM_TAX_NO:
        return _flag(SETTING_BLOCK_TAX_NO, True)
    if dimension in (DIM_NAME, DIM_NAME_REGION, DIM_NAME_PHONE_REGION):
        return _flag(SETTING_BLOCK_NAME, True)
    return True


def block_pool_or_deleted_enabled():
    return _flag(SETTING_BLOCK_POOL_DELETED, True)


def relation_note_required():
    return _flag(SETTING_RELATION_NOTE_REQUIRED, True)


def address_threshold():
    raw = _setting(SETTING_ADDRESS_THRESHOLD, None)
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_ADDRESS_THRESHOLD
    if value < 0 or value > 1:
        return DEFAULT_ADDRESS_THRESHOLD
    return value


def scan_limit():
    raw = _setting(SETTING_SCAN_LIMIT, None)
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_SCAN_LIMIT
    return value if value > 0 else DEFAULT_SCAN_LIMIT


# ---------------------------------------------------------------- 类型与归一

def customer_type_of(raw_type):
    """旧字典值 ``type`` → CRM 三类；空值返回空串，未知值按企业处理。"""
    raw = (raw_type or "").strip()
    return _TYPE_TO_CUSTOMER_TYPE.get(raw, ENTERPRISE if raw else "")


def resolve_customer_type(data):
    """从表单字典取 ``customer_type``；缺失时由 ``type`` 派生（D20 收口）。"""
    explicit = (data.get("customer_type") or "").strip()
    if explicit:
        return explicit
    return customer_type_of(data.get("type"))


def normalize_name(name):
    """兼容旧调用点：名称归一唯一口径在 ``domain.masterdata.name_key``。"""
    return name_key(name)


def normalize_phone(phone):
    """电话标准化：NFKC + 去掉分隔符（空格/连字符/括号/点）。"""
    text = unicodedata.normalize("NFKC", str(phone or ""))
    return re.sub(r"[\s\-()（）.．·]+", "", text)


def normalize_region(region):
    text = unicodedata.normalize("NFKC", region or "").strip()
    return re.sub(r"[省市县区]$", "", text)  # "邯郸市" 与 "邯郸" 等价


def normalize_address(address):
    """地址标准化（只用于相似度，不落库）：NFKC + 去空白 + 去常见分隔标点。"""
    text = unicodedata.normalize("NFKC", str(address or ""))
    text = re.sub(r"[\s\u3000]+", "", text)
    return re.sub(r"[,，。.;；、\-—()（）]+", "", text)


def trigrams(text):
    """三元组集合（pg_trgm 同款：两端补空格做词边界）。"""
    padded = "  " + text + " "
    if len(padded) < 3:
        return set()
    return {padded[i:i + 3] for i in range(len(padded) - 2)}


def trigram_similarity(left, right):
    """三元组相似度 = |A∩B| / |A∪B|（PostgreSQL pg_trgm ``similarity`` 同式）。"""
    a, b = trigrams(normalize_address(left)), trigrams(normalize_address(right))
    if not a or not b:
        return 0.0
    shared = len(a & b)
    if not shared:
        return 0.0
    return shared / float(len(a) + len(b) - shared)


def first_char_key(name):
    """名称首字（§7.3 候选集收窄用）。"""
    key = name_key(name)
    return key[:1] if key else ""


# ---------------------------------------------------------------- 查询口径

def _dedup_query(exclude_id=None):
    """**唯一性阻断口径**：含已删除、含公共池/锁定（表7-1 第五行，D33）。

    不要为了「查不出已删除客户」把它换成 ``_active_query``：唯一索引是
    ``is_deleted = false`` 的部分索引，已删除档案的重复只能靠这里兜。
    """
    query = Customer.query
    if exclude_id is not None:
        query = query.filter(Customer.id != exclude_id)
    return query


def _active_query(exclude_id=None):
    """**可编辑/可引用口径**：排除已删除（别处引用同一概念时用这个）。"""
    query = Customer.query.filter(Customer.is_deleted.is_(False))
    if exclude_id is not None:
        query = query.filter(Customer.id != exclude_id)
    return query


def _rows_by_name(name, exclude_id=None, limit=None):
    if not name:
        return []
    query = _dedup_query(exclude_id).filter(Customer.std_name == name)
    if limit:
        query = query.limit(limit)
    return query.all()


def _rows_by_tax_no(tax_key, exclude_id=None, limit=None):
    if not tax_key:
        return []
    query = _dedup_query(exclude_id).filter(Customer.tax_no == tax_key)
    if limit:
        query = query.limit(limit)
    return query.all()


def existing_key_maps(include_deleted=True):
    """库内归一键 → ``(customer_no, name, is_deleted)``；导入等批量入口共用。

    R4-1「所有查重入口共用同一校验服务」：批量入口不逐行调 detect（上千行会
    N 次打库），但键的算法与查重完全同源（``name_key`` / ``tax_no_key``），
    且默认包含已删除档案（与 ``detect`` 的阻断口径一致，D33）。
    """
    query = Customer.query
    if not include_deleted:
        query = query.filter(Customer.is_deleted.is_(False))
    rows = query.with_entities(
        Customer.customer_no, Customer.name, Customer.std_name,
        Customer.tax_no, Customer.is_deleted,
    ).all()
    names, taxes = {}, {}
    for no, name, std, tax, deleted in rows:
        entry = (no, name, bool(deleted))
        if std:
            names.setdefault(std, entry)
        if tax:
            taxes.setdefault(tax, entry)
    return names, taxes


# ---------------------------------------------------------------- 结果结构

class DuplicateResult(list):
    """查重结果：本体是 **blockers 列表**（向后兼容旧的一维列表调用方）。

    ``warnings`` 是提示级命中的摘要列表；``blockers`` 是同一份列表的显式别名。
    旧调用方（``if dupes:`` / ``dupes[0]["name"]`` / ``assertEqual(dupes, [])``）
    行为不变，新调用方读 ``.warnings``。
    """

    def __init__(self, blockers=(), warnings=()):
        super().__init__(blockers)
        self.warnings = list(warnings)

    @property
    def blockers(self):
        return list(self)

    @property
    def has_blockers(self):
        return bool(len(self))

    @property
    def has_warnings(self):
        return bool(self.warnings)


def _summary(row, dimension, detail=""):
    """脱敏摘要：只回名称、编号、类型、地区与命中维度。

    不回联系人 / 电话 / 信用代码等敏感字段；``is_deleted`` / ``pool_status``
    只用于让调用方产出「申请恢复 / 去公共池认领」的提示。
    """
    return {
        "id": row.id,
        "customer_no": row.customer_no,
        "name": row.name,
        "type": row.type or "",
        "region": row.region or "",
        "is_deleted": bool(row.is_deleted),
        "pool_status": row.pool_status or "",
        "dimension": dimension,
        "dimension_label": DIMENSION_LABELS.get(dimension, dimension),
        "detail": detail,
    }


def _phone_of(customer):
    """客户电话：第一个有号码的联系人电话。"""
    contacts = getattr(customer, "contacts", None) or []
    for contact in contacts:
        if contact.phone:
            return contact.phone
    return ""


def _submitted_phone(data):
    for field in PHONE_FIELDS:
        value = normalize_phone(data.get(field))
        if value:
            return value
    return ""


# ---------------------------------------------------------------- 相似度候选

def _phone_candidates(phone, exclude_id, limit):
    """电话精确比对候选：库内「有效且联系人电话非空」的客户，上限 limit 条。"""
    if not phone:
        return []
    from models import CustomerContact

    rows = (
        _active_query(exclude_id)
        .join(CustomerContact, CustomerContact.customer_id == Customer.id)
        .filter(CustomerContact.phone.isnot(None), CustomerContact.phone != "")
        .order_by(Customer.id.desc())
        .limit(limit)
        .all()
    )
    seen, result = set(), []
    for row in rows:
        if row.id in seen:
            continue
        seen.add(row.id)
        if normalize_phone(_phone_of(row)) == phone:
            result.append(row)
    return result


def _address_candidates(data, exclude_id, limit):
    """地址相似度候选集：由「地区 + 名称首字」收窄（§7.3），上限 limit 条。"""
    address = (data.get("address") or "").strip()
    if not address:
        return []
    query = _active_query(exclude_id).filter(
        Customer.address.isnot(None), Customer.address != "")
    region = normalize_region(data.get("region"))
    if region:
        from sqlalchemy import or_

        query = query.filter(or_(
            Customer.region.ilike(f"%{region}%"),
            Customer.region.is_(None),
            Customer.region == "",
        ))
    head = first_char_key(data.get("name"))
    if head:
        query = query.filter(Customer.name.ilike(f"{head}%"))
    return query.order_by(Customer.id.desc()).limit(limit).all()


# ---------------------------------------------------------------- 主入口

def detect(data, exclude_id=None, limit=20, with_warnings=True):
    """检测重复客户，返回 :class:`DuplicateResult`（blockers 列表 + warnings）。

    data 需含 ``type``（或显式 ``customer_type``）及对应判定字段；
    exclude_id 用于编辑时排除自身。``with_warnings=False`` 时只算阻断维度
    （用于写库前兜底回读等只需阻断结论的场合）。
    """
    ctype = resolve_customer_type(data)
    name = name_key(data.get("name"))
    tax = tax_no_key(data.get("tax_no") or data.get("credit_code"))

    hits = []          # [(row, dimension, detail)]
    seen = set()

    def collect(rows, dimension, detail=""):
        for row in rows:
            if row.id in seen:
                continue
            seen.add(row.id)
            hits.append((row, dimension, detail))

    # 税号与分类无关，唯一性最高；唯一索引覆盖所有有效客户，先按它查。
    collect(_rows_by_tax_no(tax, exclude_id), DIM_TAX_NO)

    if ctype in ("", ENTERPRISE):
        # 企业 / 分类未知：名称归一后相等即判重（与 std_name 索引同口径，表7-1 第一行）
        collect(_rows_by_name(name, exclude_id), DIM_NAME)
    elif ctype == INDIVIDUAL:
        # 个人：同名太多，保留「名称 + 电话 + 地区」组合，避免误伤
        phone = normalize_phone(_submitted_phone(data))
        region = normalize_region(data.get("region"))
        if phone and region and name:
            for row in _rows_by_name(name, exclude_id):
                if (normalize_phone(_phone_of(row)) == phone
                        and normalize_region(row.region) == region):
                    collect([row], DIM_NAME_PHONE_REGION)
    elif ctype == GOVERNMENT:
        region = normalize_region(data.get("region"))
        if region and name:
            for row in _rows_by_name(name, exclude_id):
                if normalize_region(row.region) == region:
                    collect([row], DIM_NAME_REGION)
    else:
        # 历史自由分类值：退化为名称 + 税号，不漏查
        collect(_rows_by_name(name, exclude_id), DIM_NAME)

    blockers, warnings = [], []
    for row, dimension, detail in hits:
        pool_or_deleted = bool(row.is_deleted) or row.pool_status in ("public", "locked")
        if dimension in BLOCKER_DIMENSIONS and not block_enabled(dimension):
            # §7.3：是否阻断可配置。关掉阻断时降级为提示，不静默放行。
            warnings.append(_summary(row, dimension, detail))
            continue
        if pool_or_deleted and not block_pool_or_deleted_enabled():
            warnings.append(_summary(row, DIM_POOL_OR_DELETED, detail))
            continue
        blockers.append(_summary(row, dimension, detail))

    if with_warnings:
        warnings.extend(_similarity_warnings(data, exclude_id, seen))

    return DuplicateResult(blockers[:limit], warnings[:limit])


def _similarity_warnings(data, exclude_id, already_seen):
    """提示级：联系电话（D30）+ 企业地址三元组相似度（D31）。"""
    threshold = address_threshold()
    limit = scan_limit()
    result = []

    phone = _submitted_phone(data)
    if phone:
        for row in _phone_candidates(phone, exclude_id, limit):
            if row.id in already_seen:
                continue
            already_seen.add(row.id)
            result.append(_summary(row, DIM_PHONE))

    address = (data.get("address") or "").strip()
    if address:
        for row in _address_candidates(data, exclude_id, limit):
            if row.id in already_seen:
                continue
            score = trigram_similarity(address, row.address)
            if score < threshold:
                continue
            already_seen.add(row.id)
            result.append(_summary(
                row, DIM_ADDRESS, f"地址相似度 {score:.2f}（阈值 {threshold:.2f}）"))
    return result


def is_duplicate(data, exclude_id=None):
    """布尔判断，供保存服务在写库前拦截（只看阻断级，提示级不算重复）。"""
    return bool(detect(data, exclude_id=exclude_id, limit=1, with_warnings=False))


def claim_blockers(customer, exclude_id=None):
    """认领入口（§7.1 第三个入口）的阻断级查重。

    ``claim`` 只能对公共池客户发起；若该客户的名称/税号与另一份档案（含已删除）
    归一后相同，说明认领它会造出重复记录，应在生成认领单前拦下（R4-1）。
    注意：本函数只做查重判定，**不做权限判定**，调用方必须先过可见性/授权。
    """
    if customer is None:
        return []
    data = {
        "name": customer.name,
        "tax_no": customer.tax_no,
        "credit_code": customer.credit_code,
        "type": customer.type,
        "customer_type": customer.customer_type,
        "region": customer.region,
    }
    return detect(
        data,
        exclude_id=exclude_id if exclude_id is not None else customer.id,
        with_warnings=False,
    )
