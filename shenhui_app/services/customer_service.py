"""客户应用服务：编排建档、编辑、联系人、跟进的完整用例。

规则在 domain/customer.py，存取在 repositories/customer_repo.py，
本层负责把"校验 → 查重 → 补默认值 → 写库 → 记日志 → 附件"串成一步。
"""
from datetime import date, datetime

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from config import SUPER_ADMIN
from domain.context import (GM, MANAGER, STAFF, SUPER, PermissionCode,
                            role_of)
from domain import customer as rules
from domain import customer_pool as pool_rules
from domain.dept_tree import DeptTree
from domain.masterdata import (apply_customer_tax_rules, name_key,
                               tax_no_key)
from extensions import db
from models import (Attachment, Customer, CustomerClaim,
                    CustomerCoOwner, CustomerContact, CustomerFollowup,
                    CustomerRelation, CustomerReleaseRequest,
                    CustomerStageHistory, CustomerTransferRequest, Dept, User,
                    USER_STATUS_ACTIVE, normalize_segment,
                    sync_customer_segment)
from repositories import customer_repo as repo
from utils import customer_duplicate as duplicate
from utils.audit import write_log
from utils.context_factory import build_permission_context
from utils.dateutil_cn import parse_cn_date
from utils.people import user_name

# V1.3 §4.4 客户阶段六值：权威枚举在 ``domain.customer``（阶段状态机同处），
# 这里 re-export 供模板与既有调用方（``svc.CUSTOMER_STAGES``）继续使用。
CUSTOMER_STAGES = rules.CUSTOMER_STAGES
STAGE_DEFAULT = rules.STAGE_DEFAULT

# 关键字段（V1.3 §3.1.1）：修改必须二次确认并留痕。字段 → 留痕用中文标签。
# D28：credit_code 纳入关键字段——tax_no 为空时改 credit_code 会被模型钩子
# 派生改写 tax_no，必须同样走二次确认与留痕，不能静默改税号。
# R1-8 后 owner_id 已不可能经本函数发生变更（见 _reject_ownership_change），
# 此处保留该行作为纵深防御：一旦将来有人重新打开归属写入，二次确认与留痕仍在。
KEY_FIELDS = (("name", "名称"), ("tax_no", "税号"),
              ("credit_code", "统一社会信用代码"), ("owner_id", "归属"))

# 触发查重的关键字段：改这些都可能命中 R4 的"名称/税号重复"。
DUPLICATE_KEY_FIELDS = ("name", "tax_no", "credit_code")

# R4-3（V1.3 §7 表7-2）：命中**提示级**相似客户时，必须填「主体关系说明」才允许保存，
# 说明写入备注（详情页可见，customer_detail.html 已展示 remark）。
RELATION_NOTE_FIELD = duplicate.RELATION_NOTE_FIELD
RELATION_NOTE_PREFIX = "【主体关系说明】"

# 表单里的联系人字段：客户表没有 phone 列（电话在主联系人上），所以这两个键
# 不能进 Customer(**data)/setattr，由 _sync_primary_contact 单独落到
# customer_contacts；建档时带上电话，查重（D30 电话维度）才有输入源。
CONTACT_FIELDS = (
    "contact_name", "contact_phone", "contact_wechat", "contact_other",
)
DEFAULT_CONTACT_NAME = "主要联系人"

# 非 customers 表列的提交键：构造实体/写字段时必须摘掉（否则 Customer(**data) 报错）。
# deal_date / basis 是 R1-6 成交两要素的表单键（不落 customers 表：成交日期落
# last_deal_date，判定依据落阶段流水 reason/日志）。
NON_COLUMN_FIELDS = CONTACT_FIELDS + (RELATION_NOTE_FIELD, "deal_date", "basis")

# V1.3 §3.1.2：一名客户 0～5 名协办人（合并时同样不得突破上限）。
MAX_CO_OWNERS = 5

# R4-4：合并仅管理员；从记录的进展/阶段流水/协办关系并入主记录并标注来源
MERGE_ADMIN_ONLY = "客户合并仅系统管理员可执行（V1.3 R4-4）"
MERGE_SOURCE_MARK = "合并来源"

# R1-8：客户与主负责人的归属变更**只能**通过移交或释放完成，任何入口都不允许
# 直接改写归属字段。owner_id 与 dept_id（归属部门，R3-3 与归属同事务更新）因此
# 从通用编辑路径彻底摘除；归属变更走 services/customer_transfer_service.py，
# 由它在单一事务内「更新主负责人与归属部门 + 写归属变更流水」（R3-3）。
OWNERSHIP_FIELDS = (("owner_id", "主负责人"), ("dept_id", "归属部门"))
OWNERSHIP_REJECT_MESSAGE = (
    "归属变更请走移交：{label}属于客户归属字段，通用编辑不允许修改"
    "（V1.3 R1-8：任何入口都不允许直接改写归属字段；R3-3：归属变更在单一事务内"
    "更新主负责人与归属部门并写归属变更流水）。请在客户列表/详情页使用「移交」功能。"
)

# R5-1：进展三项必填（跟进方式 / 内容摘要 / 下次跟进时间）+ 内容摘要 ≥10 字。
FOLLOWUP_MIN_CONTENT = 10
FOLLOWUP_CONTENT_TOO_SHORT = (
    f"内容摘要不少于 {FOLLOWUP_MIN_CONTENT} 字（V1.3 R5-1：防止空填）"
)

# R5-4：升级确认的表单参数与取值（提示与确认都走表单参数，前端不做硬判断改库）
UPGRADE_CHOICE_FIELD = "upgrade_choice"
UPGRADE_YES = "yes"
UPGRADE_NO = "no"

# D26：这些字段的"缺失"与"显式置空"必须区分——
#   * 键不在 data（或值是 None）→ 调用方没带这个字段 → 保留原值；
#   * 显式传空串（""/" "）→ 用户显式清空 → 命中 _reject_ownership_change 被拒绝
#     （R1-8：显式清空归属同样是"直接改写归属字段"，不得经通用编辑完成）。
# 表单路径（blueprints/customers.py:form_data）恒定带这两个键，空选择会变成
# None；若直接 setattr 会把归属/部门静默清空（客户变成"私有但无主负责人"，
# 对所有人不可见），故 None 必须剔除。
NULLABLE_ON_EMPTY_FIELDS = ("owner_id", "dept_id")

# 表单路径恒定带上这个键（未勾选为空）；直接调用服务（脚本/测试/迁移）不带该键
# 时视为已确认，避免破坏非表单调用方（见 update_customer 的说明）。
CONFIRM_FIELD = "confirm"


def normalize_stage(value, default=STAGE_DEFAULT):
    """阶段收敛到 V1.3 六值：空值取默认；非法值返回 None，由调用方决定拒绝/留空。"""
    text = (value or "").strip()
    if not text:
        return default
    return text if text in CUSTOMER_STAGES else None


def _key_value(field, value):
    """关键字段的比较口径：名称/税号/信用代码用统一归一，避免只改空格也被判定为变更。"""
    if field == "name":
        return name_key(value)
    if field in ("tax_no", "credit_code"):
        return tax_no_key(value)
    return value


class ValidationError(Exception):
    """用例校验失败，携带给用户的提示与回填数据。"""

    def __init__(self, message, data=None):
        super().__init__(message)
        self.message = message
        self.data = data or {}


class ConfirmRequired(Exception):
    """关键字段变更需要二次确认：本次不落库，由路由提示后重新提交。"""

    def __init__(self, message, changes, data=None):
        super().__init__(message)
        self.message = message
        self.changes = changes      # [(field, label, 旧值, 新值), ...]
        self.data = data or {}


def _warnings_of(result):
    """查重结果里的提示级命中；兼容非 DuplicateResult（测试里的桩返回 []）。"""
    return list(getattr(result, "warnings", None) or [])


def _relation_note_of(data):
    return (data.get(RELATION_NOTE_FIELD) or "").strip()


def _relation_note_error(warnings, data):
    """R4-3：相似客户未填主体关系说明 → 拒绝保存，并把候选回填给表单。"""
    names = "、".join(
        f"{w['name']}（{w['customer_no']}｜{w['dimension_label']}）" for w in warnings[:5])
    return ValidationError(
        f"检测到相似客户：{names}。确需新增请填写「主体关系说明」后保存"
        "（V1.3 R4-3：说明写入备注并可在详情查看）",
        dict(data, duplicate_warnings=warnings),
    )


def _with_relation_note(remark, note):
    """把主体关系说明追加进备注（保留原有备注，不覆盖）。"""
    base = (remark or "").strip()
    block = f"{RELATION_NOTE_PREFIX}{note}"
    return f"{base}\n{block}" if base else block


def _primary_contact(customer):
    contacts = list(getattr(customer, "contacts", None) or [])
    if not contacts:
        return None
    for contact in contacts:
        if contact.is_primary:
            return contact
    return contacts[0]


def _sync_primary_contact(customer, data):
    """把表单里的联系人/联系电话落到主联系人（建档时补全 R1 的「联系人」待办）。

    只在调用方确实带了值时才写：字段缺失或为空一律不动已有联系人，
    避免通用编辑路径把用户维护好的联系人清掉。
    """
    name = (data.get("contact_name") or "").strip()
    phone = (data.get("contact_phone") or "").strip()
    wechat = (data.get("contact_wechat") or "").strip()
    other = (data.get("contact_other") or "").strip()
    if not any((name, phone, wechat, other)):
        return None
    contact = _primary_contact(customer)
    if contact is None:
        contact = CustomerContact(
            customer_id=customer.id,
            name=name or DEFAULT_CONTACT_NAME,
            phone=phone,
            wechat=wechat,
            other_contact=other,
            is_primary=True,
        )
        db.session.add(contact)
        return contact
    if name:
        contact.name = name
    if phone:
        contact.phone = phone
    if wechat:
        contact.wechat = wechat
    if other:
        contact.other_contact = other
    return contact


OWNER_ASSIGN_DENIED = "无权指定客户负责人"


def _requested_owner_id(value):
    """负责人表单值归一；空值表示未指定，非法值由调用方按越权拒绝。"""
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValueError
    try:
        owner_id = int(value)
    except (TypeError, ValueError):
        raise ValueError from None
    if owner_id <= 0:
        raise ValueError
    return owner_id


def _active_employee(user):
    return bool(user is not None
                and getattr(user, "status", USER_STATUS_ACTIVE) == USER_STATUS_ACTIVE)


def _manager_dept_ids(actor):
    """经理可用的「本部门及子部门」id 集合；部门树取完整快照后再收窄。"""
    dept_id = getattr(actor, "dept_id", None)
    if dept_id is None:
        return frozenset()
    return DeptTree(Dept.query.all()).descendant_ids(dept_id)


def assignable_owner_users(actor):
    """建档页可选负责人：员工仅本人，经理本部门及子部门，总经理/超管全部在职人员。"""
    users = repo.active_users()
    role = role_of(actor)
    if role == STAFF:
        actor_id = getattr(actor, "id", None)
        selected = [user for user in users if user.id == actor_id]
    elif role == MANAGER:
        allowed_depts = _manager_dept_ids(actor)
        actor_id = getattr(actor, "id", None)
        selected = [
            user for user in users
            if user.id == actor_id or user.dept_id in allowed_depts
        ]
    elif role in (GM, SUPER):
        selected = users
    else:
        selected = []
    return sorted(selected, key=lambda user: (user.real_name or user.username, user.id))


def resolve_customer_owner(data, actor):
    """解析并强制校验建档/导入负责人，返回最终负责人。

    - 未提交 owner_id：当前登录人；
    - 员工：只能指定本人；
    - 部门经理：可指定本部门及子部门在职员工；
    - 总经理/超管：可指定任意在职员工。

    负责人姓名与归属部门都必须由最终负责人派生，不接受表单传入值。
    """
    data = data if isinstance(data, dict) else {}
    try:
        owner_id = _requested_owner_id(data.get("owner_id"))
    except ValueError:
        raise ValidationError(OWNER_ASSIGN_DENIED, data) from None

    actor_id = getattr(actor, "id", None)
    if owner_id is None or owner_id == actor_id:
        owner = actor
    else:
        owner = db.session.get(User, owner_id)

    if not _active_employee(owner):
        raise ValidationError(OWNER_ASSIGN_DENIED, data)

    if owner_id is not None and owner_id != actor_id:
        role = role_of(actor)
        if role == MANAGER:
            allowed = owner.dept_id in _manager_dept_ids(actor)
        else:
            allowed = role in (GM, SUPER)
        if not allowed:
            raise ValidationError(OWNER_ASSIGN_DENIED, data)
    return owner


def build_customer(data, actor, owner=None):
    """把表单字典组装成 Customer 实体，负责人/部门/姓名均由服务端派生。"""
    owner = owner or resolve_customer_owner(data, actor)
    entity = Customer(**{
        key: value for key, value in data.items() if key not in NON_COLUMN_FIELDS
    })
    entity.status = rules.default_status(data.get("status"))
    entity.level = rules.normalize_level(data.get("level"), default=(data.get("level") or "B"))
    entity.created_by_id = getattr(actor, "id", None)
    entity.owner_id = owner.id
    entity.owner_name = owner.real_name or owner.username
    # 负责人是归属的唯一来源；只有负责人本身没有部门时才回落操作人部门。
    entity.dept_id = owner.dept_id or getattr(actor, "dept_id", None)
    # C1 / 施工单 0010：板块随归属部门同步（与 dept_id **同事务**）。客户不手工选
    # 板块，表单里就算塞了 segment 也在这里被覆盖成部门板块，杜绝口径漂移。
    sync_customer_segment(entity)
    # CRM 默认私有池：权威字段是 pool_status（旧 pool 由模型钩子单向双写，
    # 清单 #5）；customer_type 未显式给出时按旧 type 字段派生（与查重同一份映射）
    if not entity.pool_status:
        entity.pool_status = pool_rules.PRIVATE
    if not entity.customer_type:
        entity.customer_type = duplicate.resolve_customer_type(data)
    return entity


def sync_dept_customers_segment(dept, segment=None):
    """部门改板块标签时，把该部门名下**私有客户**的板块一起同步（返回更新行数）。

    C1 / 施工单 0010 §二.2 要求历史客户板块「从当前归属部门取」；但迁移执行那一刻
    没有任何部门打过标签，所以真正的补正在**给部门打标签/改标签**的这一刻发生，
    否则会永久留下「部门是国内、客户仍是未分类」的口径漂移。

    只动 ``pool_status='private' AND dept_id=本部门`` 的行：公共池/锁定客户的
    ``dept_id`` 已清空（D66），按施工单「不猜」保持原值，等业务人工批量打标
    （待确认项 3）。释放/锁定路径永不调用本函数（只清 dept_id、不清 segment）。
    """
    value = normalize_segment(segment if segment is not None else dept.segment)
    return (
        Customer.query
        .filter(Customer.dept_id == dept.id,
                Customer.pool_status == pool_rules.PRIVATE)
        .update({"segment": value, "updated_at": datetime.now()},
                synchronize_session="fetch")
    )


def _duplicate_error(candidates, data):
    """阻断级重复的业务提示（不暴露 23505/500，见 D20）。

    表7-1 第五行：公共池与已删除档案命中时要给出「去公共池认领 / 申请恢复」的
    指引，而不是笼统说"重复"。
    """
    first = candidates[0]
    if first.get("is_deleted"):
        hint = "该客户档案已（逻辑）删除，请先申请恢复，不允许重复建档"
    elif first.get("pool_status") in ("public", "locked"):
        hint = "该客户已在公共客户池，请先到公共池认领，不允许重复建档"
    else:
        hint = "不允许重复建档"
    return ValidationError(
        f"疑似重复客户：{first['name']}（{first['customer_no']}），{hint}"
        f"（命中：{first.get('dimension_label', '')}）",
        dict(data, duplicate_candidates=candidates),
    )




def _apply_market(data, existing=None, is_create=False):
    """国别派生市场维度（2026-12-18 取代「登记为国际客户」勾选框）。

    - country 非空且能识别：统一成中文短名；中国→国内，其它→国际；
    - country 为空：表单兼容旧调用方按国内处理；历史「国际但未标国别」记录在
      显式更新时保留国际，避免一次普通编辑把老数据静默改回国内；
    - 旧 direct-call 仍传 ``international`` 时兼容：未给 country 且勾选→国际；
    - 更新路径没有带 country/international 时完全不动 market/country。
    """
    from services import country_service

    has_country = "country" in data
    has_flag = "international" in data
    if not is_create and not has_country and not has_flag:
        return data
    international = data.pop("international", None)
    raw = data.get("country")
    raw = raw.strip() if isinstance(raw, str) else ""
    if raw:
        canon = country_service.canonical_country(raw)
        if not canon:
            raise ValidationError(
                f"国别「{raw}」无法识别，请从输入提示的候选国家/地区中选择", data)
        data["country"] = canon
        data["market"] = "国际" if canon != country_service.CHINA else "国内"
        return data
    if international is True:
        data["market"] = "国际"
        data["country"] = None
        return data
    if existing is not None and not has_country:
        # 旧 direct-call 没传 country 也没有明确勾选：保持原市场不变
        return data
    if (existing is not None and (existing.market or "") == "国际"
            and not (existing.country or "").strip()
            and raw == "" and international is not False
            and data.get("market") != "国内"):
        # 历史国际客户未标国别，普通编辑先保持国际状态等用户补选国别
        data["market"] = "国际"
        data["country"] = None
        return data
    data["market"] = "国内"
    data["country"] = None
    return data


def _validate_country_region(data, existing=None):
    """行政归属校验：境外地区必须属于所选国家（防止「美国 + 河北省」）。

    - 显式带 country（表单路径）：中国也校验省/市/区县或企业自定义地区；
    - direct-call 未带 country：只有原记录本身有明确国别/国际身份时，才按原
      国别校验新地区；旧国内客户无 country 的 historical 写入保持原兼容行为；
    - 国别与地区都未变的旧数据不拦（避免历史自由文本导致其它字段无法保存）。
    """
    from services import country_service

    old_country = (country_service.customer_country_value(existing)
                   if existing is not None else "")
    raw_old = ((existing.country or "").strip() if existing is not None else "")
    if "country" in data:
        country = (data.get("country") or "").strip()
    elif existing is not None and (raw_old or (existing.market or "") == "国际"):
        country = old_country
    else:
        country = ""
    if not country or "region" not in data:
        return data
    region = (data.get("region") or "").strip()
    old_region = ((existing.region or "").strip() if existing is not None else "")
    same_country = (
        existing is not None
        and country_service.canonical_country(country) == old_country
    )
    if same_country and region == old_region:
        return data
    if not region:
        return data
    if not country_service.region_matches_country(country, region):
        raise ValidationError(
            f"地区「{region}」不属于所选国别「{country}」或无法唯一识别，"
            "请从该国家的州/省、城市候选中重新选择", data)
    canon = country_service.canonical_region(country, region)
    if canon:
        data["region"] = canon
    return data


def _resolve_product_category(data, actor, existing=None):
    """产品大类选项目录（2026-12-18）：未列出的新值需表单确认后才自动入目录。"""
    from services import product_category_service as categories

    confirmed = data.pop("confirm_add_product_category", None)
    if confirmed is not None:
        if isinstance(confirmed, str):
            confirmed = confirmed.strip().lower() in ("1", "true", "yes", "on")
        else:
            confirmed = bool(confirmed)
    if existing is None or "product_category" in data:
        current = getattr(existing, "product_category", None)
        try:
            data["product_category"] = categories.resolve_for_customer(
                data.get("product_category"), actor,
                confirmed=confirmed, current_value=current)
        except categories.ProductCategoryError as exc:
            raise ValidationError(exc.message, data) from None
    return data



def create_customer(data, actor, save_files=None):
    """新增客户用例。返回 (customer, file_errors)。save_files 为可选附件回调。"""

    # 自定义字段：进库前先校验，避免主表写了才报错
    from services import custom_field_service as custom_fields
    raw_custom = data.pop("__custom__", None) or {}
    data.pop(CONFIRM_FIELD, None)  # 二次确认标记只用于编辑链路
    _apply_market(data, is_create=True)
    _validate_country_region(data)
    # std_name / pool_status / segment 由服务端派生，不接受表单直接输入（TC-P0-03-007；
    # segment 是部门板块的冗余副本，随 dept_id 同步，C1 / 施工单 0010）。
    for derived in ("std_name", "pool_status", "segment", "created_by_id"):
        data.pop(derived, None)

    if not data.get("name"):
        raise ValidationError("客户名称必填", data)
    # 权限先于业务查重和其他读操作；非法负责人不进入后续建档流程。
    owner = resolve_customer_owner(data, actor)
    stage = normalize_stage(data.get("stage"))
    if stage is None:
        raise ValidationError(
            f"客户阶段「{data.get('stage')}」不在允许范围（{'、'.join(CUSTOMER_STAGES)}）", data)
    data["stage"] = stage
    # 税号按客户类型收敛：企业只录统一社会信用代码，税号服务端派生且不接受
    # 表单改写；个人不登记信用代码/税号；政府/事业单位保留存量差异。
    apply_customer_tax_rules(data, duplicate.resolve_customer_type(data))
    # R1-6 一致性（B1）：建档直接建成「成交」同样是"标记成交"，
    # 必须同时给成交日期与判定依据 —— 否则建档就是绕过 R1-6 的旁路。
    # 校验实现与阶段变更共用 customer_stage_service.require_deal_evidence，
    # 不在这里复制一份口径。
    if rules.stage_requires_deal_evidence(stage):
        from services import customer_stage_service as stage_svc
        try:
            data["last_deal_date"] = stage_svc.require_deal_evidence(
                data.get("deal_date"), data.get("basis"))
        except stage_svc.StageError as exc:
            raise ValidationError(str(exc), data) from None
    cf_fields = custom_fields.form_fields() if raw_custom else []
    cf_cleaned = custom_fields.clean_values(cf_fields, raw_custom)
    _resolve_product_category(data, actor)
    if not data.get("customer_no"):
        prefix = f"KH-{date.today().year}-"
        data["customer_no"] = rules.next_customer_no(repo.numbers_with_prefix(prefix))
    if repo.exists_by_no(data["customer_no"]):
        raise ValidationError("客户编号已存在", data)
    code = (data.get("credit_code") or "").strip()
    if repo.exists_by_credit_code(code):
        raise ValidationError("统一社会信用代码已存在，疑似重复建档", data)
    # CRM 三类查重（企业/个人/政府），全局唯一，命中即拦截。
    # D20：detect 内部用 resolve_customer_type 从 type 派生 customer_type，
    # 录入表单只给 type 也能真正生效。
    dupes = duplicate.detect(data)
    if dupes:
        raise _duplicate_error(dupes, data)
    # R4-3：提示级相似（电话 / 地址相似度）不阻断，但必须填主体关系说明；
    # 说明追加进备注（详情页可见），不改写用户原有备注。
    warnings = _warnings_of(dupes)
    if warnings and duplicate.relation_note_required():
        note = _relation_note_of(data)
        if not note:
            raise _relation_note_error(warnings, data)
        data["remark"] = _with_relation_note(data.get("remark"), note)

    # 校验通过后再取开关：校验失败回填表单时仍能保住勾选状态
    also_supplier = bool(data.pop("also_supplier", False))
    customer = build_customer(data, actor, owner=owner)
    try:
        repo.add(customer)
        db.session.flush()
    except IntegrityError:
        # 兜底：并发窗口里仍可能撞 ux_customers_std_name_active / tax_no。
        # 回滚后回读冲突对象，给业务提示而不是把 23505 抛成 500。
        db.session.rollback()
        dupes = duplicate.detect(data, limit=1)
        if dupes:
            raise _duplicate_error(dupes, data) from None
        raise ValidationError("客户编号或名称与已有档案冲突，保存失败", data) from None
    if warnings:
        write_log("主体关系说明", "客户", customer.customer_no,
                  f"{RELATION_NOTE_PREFIX}{_relation_note_of(data)}")
    _sync_primary_contact(customer, data)
    if cf_cleaned:
        custom_fields.save_values(custom_fields.BIZ_CUSTOMER, customer.id,
                                  raw_custom, fields=cf_fields, cleaned=cf_cleaned)

    n_files, file_errors = (0, [])
    if save_files:
        n_files, file_errors = save_files(customer)

    write_log("登记", "客户", customer.customer_no, customer.name)
    if also_supplier:
        from services import party_service
        _supplier, created = party_service.ensure_supplier(customer, actor)
        if created:
            write_log("关联主数据", "客户", customer.customer_no, "同步建立供应商档案")
    db.session.commit()
    from domain.events import publish, CUSTOMER_CREATED
    publish(CUSTOMER_CREATED, {"customer_id": customer.id, "customer_no": customer.customer_no})
    return customer, n_files, file_errors


def _reject_ownership_change(customer, data):
    """R1-8：通用编辑路径不得改写归属字段（owner_id / dept_id）。

    字段缺失（或 None，已在上游剔除）视为「调用方没带这个字段」→ 保留原值；
    只要带来的值与库内当前值不同（改成别人、改成别的部门、显式清空）一律拒绝，
    并提示改走移交。归属变更的唯一合法入口是
    ``customer_transfer_service.transfer``（R3-3 单事务 + 归属变更流水）。
    """
    for field, label in OWNERSHIP_FIELDS:
        if field not in data:
            continue
        old_value = getattr(customer, field, None)
        new_value = data.get(field)
        if str(new_value if new_value is not None else "") == \
                str(old_value if old_value is not None else ""):
            continue
        raise ValidationError(
            OWNERSHIP_REJECT_MESSAGE.format(label=label), dict(data))


def update_customer(customer, data, actor, save_files=None):
    """编辑客户用例（不做编号唯一校验：编号创建后不可变）。

    客户改名/改信用代码后，历史合同不自动改写，只把快照标记为待核对；
    若客户同时是供应商，身份字段会同步到关联的供应商档案（同源要求）。

    A4：名称 / 税号 / 归属是 V1.3 §3.1.1 的关键字段，变更必须二次确认。
    判定口径以「表单是否带了确认标记」为准：
    - 表单路径：``form_data()`` 恒定带上 ``confirm`` 键（未勾选为空），
      服务在这里拦截并抛 ``ConfirmRequired``，本次不落库；
    - 直接调用服务（脚本 / 迁移 / 测试）不带该键时视为已确认，
      保持旧调用方行为不变（``test_masterdata_flow`` / ``test_party_handover_followup``）。

    R1-8（D41 配套）：本函数**不再接受**归属变更。``owner_id`` / ``dept_id`` 与库内
    当前值不同时直接抛 ``ValidationError``（提示「归属变更请走移交」），连二次确认
    机会都不给；归属只能由 ``customer_transfer_service`` 的移交/释放路径改写
    （R3-3 单事务内更新归属并写归属变更流水）。超管的归属改写同样被这一步拦下。
    """
    # 区分"表单明确没勾"与"调用方没传这个开关"，避免非表单路径误解除关联
    explicit = "also_supplier" in data
    also_supplier = bool(data.pop("also_supplier", False))
    # 0029 市场维度派生：直接调用服务不带 international 键时按国内处理，
    # 与 create_customer 口径一致（旧调用方行为不变）。
    if "international" in data or "country" in data:
        _apply_market(data, existing=customer)
    _validate_country_region(data, existing=customer)
    # 二次确认标记：先记录"带没带"，再取"是不是 1"
    _confirmation_supplied = CONFIRM_FIELD in data
    _confirmed = str(data.pop(CONFIRM_FIELD, "") or "").strip() == "1"
    from services import custom_field_service as custom_fields
    raw_custom = data.pop("__custom__", None) or {}
    # std_name / pool_status / segment 由服务端派生，不接受表单直接输入（TC-P0-03-007；
    # segment 是部门板块的冗余副本，随 dept_id 同步，C1 / 施工单 0010）。
    for derived in ("std_name", "pool_status", "segment"):
        data.pop(derived, None)
    if not data.get("name"):
        raise ValidationError("客户名称必填", data)
    # 编号创建后不可变：表单回填异常（空值）不允许把已有编号清空
    if not (data.get("customer_no") or "").strip():
        data.pop("customer_no", None)
    # D26：字段缺失 ≠ 显式置空。None 视为"调用方没带这个字段"（表单空选择
    # 会被 form_data 转成 None），先剔除，避免 setattr 把归属/部门静默清空；
    # 显式空串保留在 data 里，走下面的清空 + 关键字段二次确认。
    for field in NULLABLE_ON_EMPTY_FIELDS:
        if field in data and data[field] is None:
            data.pop(field)
    # 阶段：表单没选（空）时不改阶段；非法值直接拒绝（TC-P0-06-001）。
    # D53 修复：阶段不再经通用 setattr 直接改写 —— 交给 customer_stage_service
    # 在同一事务里校验 R1-6/R1-13 并写阶段流水（见下方 pending_stage 处理）。
    pending_stage = None
    if "stage" in data:
        text = (data.get("stage") or "").strip()
        if text:
            stage = normalize_stage(text)
            if stage is None:
                raise ValidationError(
                    f"客户阶段「{text}」不在允许范围（{'、'.join(CUSTOMER_STAGES)}）", data)
            pending_stage = stage
        data.pop("stage")

    # R1-8：归属（owner_id / dept_id）不得经通用编辑路径改写——必须在
    # 「关键字段二次确认」之前直接拒绝，给出明确提示而不是让用户去确认一次
    # 注定不合法的归属变更。移交/释放服务不走本函数，不受影响。
    _reject_ownership_change(customer, data)

    # 税号按客户类型收敛（与建档同一口径）。表单没带 type 时用库内既有类型，
    # 避免个人客户被历史隐藏字段回填值悄悄改写税号；政府/事业单位不强制统一。
    ctype = (
        duplicate.customer_type_of(data.get("type")) if "type" in data
        else (getattr(customer, "customer_type", None) or getattr(customer, "type", None))
    )
    apply_customer_tax_rules(data, ctype)

    # 关键字段前后值（名称/税号按归一比较，只改空格不算变更）
    changes = []
    for field, label in KEY_FIELDS:
        if field not in data:
            continue
        old_value = getattr(customer, field, None)
        new_value = data.get(field)
        if _key_value(field, old_value) != _key_value(field, new_value):
            changes.append((field, label, old_value, new_value))

    # 改了名称/税号/信用代码：先查重（排除自身），命中就给业务提示而不是撞唯一索引
    dupes = duplicate.DuplicateResult()
    warnings = []
    if any(field in DUPLICATE_KEY_FIELDS for field, _l, _o, _n in changes):
        dupes = duplicate.detect(dict(data), exclude_id=customer.id, limit=5)
        if dupes:
            raise _duplicate_error(dupes, dict(data))
        warnings = _warnings_of(dupes)
        if warnings and duplicate.relation_note_required() and not _relation_note_of(data):
            raise _relation_note_error(warnings, dict(data))

    # 关键字段变更 + 表单明确未确认 → 不落库，交给路由做二次确认
    # （R1-8 后这里只剩 name / tax_no / credit_code；归属已在上面直接拒绝）
    if changes and _confirmation_supplied and not _confirmed:
        detail = _change_detail(changes)
        raise ConfirmRequired(
            f"关键字段（名称/税号）变更需二次确认：{detail}；确认后将写入操作日志。",
            changes, dict(data),
        )

    cf_fields = custom_fields.form_fields() if raw_custom else []
    cf_cleaned = custom_fields.clean_values(cf_fields, raw_custom)
    _resolve_product_category(data, actor, existing=customer)
    for key, value in data.items():
        if key == "created_by_id":
            continue
        # 表单里的联系人/关系说明不是 customers 表列，交给 _sync_primary_contact
        # 与备注处理，不能 setattr。
        if key in NON_COLUMN_FIELDS:
            continue
        # D26：显式空串 → 清空（None）；键缺失/值为 None 的已在前面剔除。
        # R1-8 后 owner_id / dept_id 到不了这里（显式空串已被 _reject_ownership_change
        # 拒绝），保留分支作为纵深防御。
        if key in NULLABLE_ON_EMPTY_FIELDS and isinstance(value, str) and not value.strip():
            setattr(customer, key, None)
            continue
        setattr(customer, key, value)
    # 旧 type 字典值变更时同步派生 customer_type（与查重同一份映射）
    if "type" in data:
        customer.customer_type = duplicate.customer_type_of(data.get("type"))
    customer.level = rules.normalize_level(customer.level, default="B")
    # R4-3：相似命中且已提供主体关系说明 → 追加进备注（详情页可见）
    if warnings:
        customer.remark = _with_relation_note(customer.remark, _relation_note_of(data))
        write_log("主体关系说明", "客户", customer.customer_no,
                  f"{RELATION_NOTE_PREFIX}{_relation_note_of(data)}")
    _sync_primary_contact(customer, data)
    if cf_cleaned:
        custom_fields.save_values(custom_fields.BIZ_CUSTOMER, customer.id,
                                  raw_custom, fields=cf_fields, cleaned=cf_cleaned)

    n_files, file_errors = (0, [])
    if save_files:
        n_files, file_errors = save_files(customer)

    from services import party_service
    if also_supplier:
        party_service.ensure_supplier(customer, actor)
    elif explicit:
        link = getattr(customer, "party_link", None)
        if link is not None:
            party_service.unlink(link, actor)
    party_service.sync_to_supplier(customer)

    # A4 留痕：关键字段变更写一条含操作人与前后值的日志；一般编辑沿用旧日志
    if changes:
        write_log("关键字段变更", "客户", customer.customer_no,
                  f"操作人 {_actor_name(actor)}：{_change_detail(changes)}")
    else:
        write_log("编辑", "客户", customer.customer_no, "修改客户档案")

    # D53：通用编辑内的阶段变更也要写阶段流水并过 R1-6/R1-13 校验。
    # 表单没有成交日期/判定依据/原因/经理确认时，change_stage 会拒绝并给出提示，
    # 用户需回客户详情页的「阶段变更」入口补全信息（服务端强制，非前端判断）。
    #
    # 【UX 待办，本波不改模板】customer_form.html 里的「客户阶段」下拉仍在，
    # 它只是**入口**、不是权威：任何经它提交的变更都要在这里过 R1-6/R1-13 的
    # 服务端校验，缺日期/依据/原因/经理确认一律拒绝并提示。正确的 UX 是把这个
    # 下拉改为只读（或只保留「线索/意向」），阶段变更统一走详情页的阶段入口；
    # 该模板不在本波允许修改的清单内，见交付报告「需要 Lead 决策」。
    if pending_stage and pending_stage != (customer.stage or STAGE_DEFAULT):
        from services import customer_stage_service as stage_svc
        try:
            stage_svc.change_stage(
                customer, pending_stage, actor,
                reason=(data.get("stage_reason") or data.get("reason") or "").strip(),
                deal_date=data.get("deal_date"),
                basis=data.get("basis"),
                manager_confirmed=str(data.get("manager_confirmed") or "") == "1",
                commit=False,
            )
        except stage_svc.StageError as exc:
            db.session.rollback()
            raise ValidationError(str(exc), dict(data)) from None

    try:
        db.session.commit()
    except IntegrityError:
        # 并发窗口里改名/改税号撞上唯一索引：回滚后回读冲突对象给业务提示
        db.session.rollback()
        dupes = duplicate.detect(dict(data), exclude_id=customer.id, limit=1)
        if dupes:
            raise _duplicate_error(dupes, dict(data)) from None
        raise ValidationError("客户名称或税号与已有档案冲突，保存失败", data) from None
    return customer, n_files, file_errors


# ---------------------------------------------------------------- R4-4 客户合并

def _merge_source_text(text, source_customer, direction="from"):
    """给被并入的数据标注来源（V1.3 R4-4：并入并标注来源）。"""
    mark = f"{MERGE_SOURCE_MARK}：{source_customer.customer_no}（{source_customer.name}）"
    base = (text or "").strip()
    if direction == "to":
        return f"{base}\n{mark}" if base else mark
    return f"{base}｜{mark}" if base else mark


def _pending_merge_applications(customer):
    """返回从记录上尚未办结、会因归档而悬空的申请类型。"""
    checks = (
        (CustomerClaim, "认领申请"),
        (CustomerReleaseRequest, "释放申请"),
        (CustomerTransferRequest, "移交申请"),
    )
    return [
        label for model, label in checks
        if db.session.query(model.id).filter(
            model.customer_id == customer.id,
            model.status == "pending",
        ).first()
    ]


def merge_customers(primary, secondary, actor):
    """R4-4：合并客户，并把从记录的从属业务数据迁到主记录。

    - **仅管理员**可执行（路由层 403，这里再判一次，服务端强制）；
    - 并入的每条数据都标注来源（``合并来源：KH-xxx（名称）``）；
    - 从记录逻辑删除（保留历史，可追溯），不物理删除（AGENTS §2.8）；
    - 协办关系去重并守住 0～5 人上限；超限时拒绝合并，不做静默截断。
    - 合同、联系人、客户关联、附件与既有三类数据在同一事务内迁移；
    - 合同只改 ``customer_id``，合同上的名称/税号等签约快照保持不变；
    - 从记录若有 pending 的认领/释放/移交申请，先拒绝并提示办结。

    为兼容既有调用方，返回值仍是主记录；迁移汇总挂在
    ``primary.merge_summary``，关联跳过明细在 ``relation_conflicts``。
    """
    role_name = getattr(getattr(actor, "role", None), "name", "")
    if role_name != SUPER_ADMIN:
        raise ValidationError(MERGE_ADMIN_ONLY)
    if primary is None or secondary is None:
        raise ValidationError("合并的主记录与从记录都必须存在")
    if primary.id == secondary.id:
        raise ValidationError("不能把客户与自身合并")

    # 固定顺序锁两行：与释放/移交申请的客户行锁串行，并串行化同一主记录上的
    # 合并、协办上限和关联上限判断。锁后必须重新读取存在性与删除状态。
    locked = Customer.query.filter(
        Customer.id.in_((primary.id, secondary.id))
    ).order_by(Customer.id.asc()).with_for_update().all()
    locked_by_id = {row.id: row for row in locked}
    primary = locked_by_id.get(primary.id)
    secondary = locked_by_id.get(secondary.id)
    if primary is None or secondary is None:
        raise ValidationError("合并的主记录与从记录都必须存在")
    if primary.is_deleted or secondary.is_deleted:
        raise ValidationError("已删除的客户不能参与合并，请先申请恢复")

    pending = _pending_merge_applications(secondary)
    if pending:
        raise ValidationError(
            f"从记录 {secondary.customer_no}（{secondary.name}）存在待处理申请："
            f"{'、'.join(pending)}；请先处理后再合并"
        )

    now = datetime.now()
    active_primary = {
        row.user_id for row in CustomerCoOwner.query.filter_by(
            customer_id=primary.id, status="active").all()
    }
    secondary_coowners = CustomerCoOwner.query.filter_by(
        customer_id=secondary.id, status="active").all()
    new_users = [row for row in secondary_coowners if row.user_id not in active_primary]
    if len(active_primary) + len(new_users) > MAX_CO_OWNERS:
        raise ValidationError(
            f"合并后协办人将达 {len(active_primary) + len(new_users)} 名，超过 "
            f"{MAX_CO_OWNERS} 名上限；请先移除部分协办关系再合并（V1.3 §3.1.2）")

    primary_has_primary_contact = CustomerContact.query.filter_by(
        customer_id=primary.id, is_primary=True).first() is not None
    moved_contacts = 0
    for contact in CustomerContact.query.filter_by(customer_id=secondary.id).all():
        contact.customer_id = primary.id
        if contact.is_primary and primary_has_primary_contact:
            contact.is_primary = False
        moved_contacts += 1

    # 关联是双向有序对：迁移后重新按 a < b 排序，并只把 active 关系计入上限。
    from services import customer_relation_service as relation_svc

    relation_limit = relation_svc.max_active_relations()
    active_relation_count = CustomerRelation.query.filter(
        CustomerRelation.status == "active",
        or_(
            CustomerRelation.customer_a_id == primary.id,
            CustomerRelation.customer_b_id == primary.id,
        ),
    ).count()
    active_target_pairs = set()
    for relation in CustomerRelation.query.filter(
            CustomerRelation.status == "active",
            or_(
                CustomerRelation.customer_a_id == primary.id,
                CustomerRelation.customer_b_id == primary.id,
            )).all():
        other_id = (relation.customer_b_id
                    if relation.customer_a_id == primary.id
                    else relation.customer_a_id)
        active_target_pairs.add(tuple(sorted((primary.id, other_id))))

    relation_rows = CustomerRelation.query.filter(or_(
        CustomerRelation.customer_a_id == secondary.id,
        CustomerRelation.customer_b_id == secondary.id,
    )).order_by(CustomerRelation.id.asc()).all()
    counterpart_ids = {
        (row.customer_b_id if row.customer_a_id == secondary.id
         else row.customer_a_id)
        for row in relation_rows
    }
    counterparts = {
        row.id: row
        for row in Customer.query.filter(Customer.id.in_(counterpart_ids)).all()
    } if counterpart_ids else {}

    moved_relations = 0
    relation_conflicts = []
    for relation in relation_rows:
        other_id = (relation.customer_b_id
                    if relation.customer_a_id == secondary.id
                    else relation.customer_a_id)
        other = counterparts.get(other_id)
        other_label = (
            f"{other.customer_no}（{other.name}）" if other
            else f"客户 #{other_id}"
        )
        prefix = f"关联 #{relation.id}（对方 {other_label}）"

        if other_id == primary.id:
            relation_conflicts.append(f"{prefix}：自关联，已跳过")
            continue

        target_pair = tuple(sorted((primary.id, other_id)))
        if relation.status == "active" and target_pair in active_target_pairs:
            relation_conflicts.append(f"{prefix}：重复对，主记录已有同一有效关联")
            continue
        if (relation.status == "active"
                and active_relation_count >= relation_limit):
            relation_conflicts.append(
                f"{prefix}：超过 {relation_limit} 条有效关联上限"
                f"（当前 {active_relation_count} 条）"
            )
            continue

        relation.customer_a_id, relation.customer_b_id = target_pair
        moved_relations += 1
        if relation.status == "active":
            active_target_pairs.add(target_pair)
            active_relation_count += 1

    moved_attachments = 0
    for attachment in Attachment.query.filter_by(
            biz_type="customer", biz_id=secondary.id).all():
        attachment.biz_id = primary.id
        moved_attachments += 1

    moved_followups = 0
    for followup in CustomerFollowup.query.filter_by(customer_id=secondary.id).all():
        followup.customer_id = primary.id
        followup.content = _merge_source_text(followup.content, secondary)
        moved_followups += 1

    moved_history = 0
    for history in CustomerStageHistory.query.filter_by(customer_id=secondary.id).all():
        history.customer_id = primary.id
        history.source = "merge"
        history.reason = _merge_source_text(history.reason, secondary)
        moved_history += 1

    moved_coowners, dropped_coowners = 0, 0
    for row in secondary_coowners:
        if row.user_id in active_primary:
            # 主记录已有同一协办人：保留主记录那条，从记录这条软失效
            row.status = "removed"
            row.removed_by = getattr(actor, "id", None)
            row.removed_at = now
            dropped_coowners += 1
            continue
        row.customer_id = primary.id
        active_primary.add(row.user_id)
        moved_coowners += 1

    primary.remark = _merge_source_text(
        primary.remark, secondary, direction="to")
    secondary.is_deleted = True
    secondary.deleted_at = now
    secondary.remark = _merge_source_text(
        secondary.remark, primary, direction="to")
    migration_summary = (
        f"联系人 {moved_contacts}、"
        f"关联 {moved_relations}（跳过 {len(relation_conflicts)}）、"
        f"附件 {moved_attachments}"
    )
    audit_detail = (
        f"从记录 {secondary.customer_no}（{secondary.name}）并入："
        f"{migration_summary}；进展 {moved_followups} 条、"
        f"阶段流水 {moved_history} 条、协办 {moved_coowners} 名"
        + (f"（{dropped_coowners} 名重复协办已合并）" if dropped_coowners else "")
        + (
            "；关联跳过明细：" + "；".join(relation_conflicts)
            if relation_conflicts else ""
        )
        + f"；操作人 {_actor_name(actor)}"
    )
    write_log(
        "合并客户", "客户", primary.customer_no,
        audit_detail)
    db.session.commit()
    primary.merge_summary = {
        "contacts": moved_contacts,
        "relations": moved_relations,
        "relations_skipped": len(relation_conflicts),
        "attachments": moved_attachments,
        "relation_conflicts": relation_conflicts,
        "followups": moved_followups,
        "stage_history": moved_history,
        "coowners": moved_coowners,
    }
    return primary


def _actor_name(actor):
    return (getattr(actor, "real_name", "") or getattr(actor, "username", "") or "系统")


def _change_detail(changes):
    """关键字段前后值文案，如：名称「旧」→「新」；归属「1」→「2」。"""
    parts = []
    for _field, label, old_value, new_value in changes:
        parts.append(f"{label}「{old_value or '—'}」→「{new_value or '—'}」")
    return "；".join(parts)


def stale_days_map(customers, today=None):
    """列表页停滞天数：先批量取本页最近有效进展日，再复用 health 服务的算法。

    逐行调用 ``customer_health_service.days_since_followup`` 会在
    ``last_followup_date`` 为空时各打一次库（N+1），所以这里用一条聚合查询把
    本页的 MAX(follow_date) 取回来，再交给服务层函数算天数与 None 口径。
    """
    from sqlalchemy import func, or_

    from services import customer_health_service as health

    ids = [c.id for c in customers]
    if not ids:
        return {}
    rows = db.session.query(
        CustomerFollowup.customer_id, func.max(CustomerFollowup.follow_date),
    ).filter(
        CustomerFollowup.customer_id.in_(ids),
        or_(CustomerFollowup.status == "active", CustomerFollowup.status.is_(None)),
    ).group_by(CustomerFollowup.customer_id).all()
    latest = {cid: max_date for cid, max_date in rows}

    class _FollowupView:
        """只带最近进展日的轻量视图，避免给真实对象赋值（不脏 session）。"""

        __slots__ = ("last_followup_date",)

        def __init__(self, value):
            self.last_followup_date = value

    result = {}
    for customer in customers:
        value = latest.get(customer.id) or customer.last_followup_date
        if value is None:
            # 本页批量结果已证明没有有效进展，与 days_since_followup 的返回口径一致
            result[customer.id] = None
        else:
            result[customer.id] = health.days_since_followup(_FollowupView(value), today)
    return result


def add_contact(customer, form, actor):
    name = (form.get("name") or "").strip()
    if not name:
        raise ValidationError("联系人姓名必填")
    is_primary = form.get("is_primary") == "1"
    existing = repo.contacts_of(customer.id)
    contact = CustomerContact(
        customer_id=customer.id,
        name=name,
        position=(form.get("position") or "").strip(),
        phone=(form.get("phone") or "").strip(),
        email=(form.get("email") or "").strip(),
        wechat=(form.get("wechat") or "").strip(),
        other_contact=(form.get("other_contact") or "").strip(),
        is_primary=is_primary,
    )
    if is_primary:
        repo.demote_primary_contacts(rules.new_primary_contact(existing, None))
    db.session.add(contact)
    write_log("新增联系人", "客户", customer.id, name)
    db.session.commit()
    return contact


def delete_contact(customer, contact_id):
    contact = repo.get_contact(contact_id, customer.id)
    if contact:
        db.session.delete(contact)
        write_log("删除联系人", "客户", customer.id, contact.name)
        db.session.commit()
    return contact


class FollowupUpgradePrompt(Exception):
    """R5-4：进展命中「已洽谈/已报价/已打样」类，等填写人确认是否升级为意向。

    这不是错误：路由收到后**不落库**，把原表单值回显成确认面板；填写人确认
    （``upgrade_choice=yes``）或保持原阶段（``upgrade_choice=no``）后重新提交。
    """

    def __init__(self, message, data=None):
        super().__init__(message)
        self.message = message
        self.data = data or {}


def _parse_next_at(raw):
    """「下次跟进时间」解析：接受 ``YYYY-MM-DD`` 与 ``YYYY-MM-DD HH:MM[:SS]``。

    返回 DateTime（只有日期时补 00:00）。解析不出来返回 None，由调用方拒绝。
    """
    text = str(raw or "").strip().replace("T", " ")
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    parsed = parse_cn_date(text)
    if parsed is None:
        return None
    return datetime(parsed.year, parsed.month, parsed.day)


def _clean_followup_input(form):
    """R5-1 服务端校验：跟进方式、内容摘要（≥10 字）、下次跟进时间均必填。"""
    way = (form.get("way") or "").strip()
    content = (form.get("content") or "").strip()
    # 新旧字段兼容读取：新表单提交 next_at，旧调用方还提交 next_date
    raw_next = form.get("next_at")
    if raw_next in (None, ""):
        raw_next = form.get("next_date")
    next_at = _parse_next_at(raw_next)

    if not way:
        raise ValidationError("跟进方式必填（V1.3 R5-1）", dict(form))
    if not content:
        raise ValidationError("内容摘要必填（V1.3 R5-1）", dict(form))
    if len(content) < FOLLOWUP_MIN_CONTENT:
        raise ValidationError(FOLLOWUP_CONTENT_TOO_SHORT, dict(form))
    if next_at is None:
        raise ValidationError("下次跟进时间必填（V1.3 R5-1）", dict(form))
    return way, content, next_at


def _followup_time(row):
    """进展记录的「时间」口径：动作日期（follow_date）优先，缺失用录入时间。"""
    follow_date = getattr(row, "follow_date", None)
    if follow_date:
        return datetime(follow_date.year, follow_date.month, follow_date.day)
    return getattr(row, "created_at", None)


def refresh_last_followup_times(customer):
    """D16 修复：``last_followup_at`` / ``last_followup_date`` 按有效进展最大时间重算。

    §5.7：``last_followup_at`` 以进展记录最大时间为准；新增 / 更正 / 作废进展后
    都必须重算，作废最新一条会自然**回退**到次大值（旧实现回填后就冻结）。
    有效口径与 ``domain.customer.active_followups`` 一致（status 为 NULL 视为有效）。
    """
    rows = CustomerFollowup.query.filter(
        CustomerFollowup.customer_id == customer.id,
        or_(
            CustomerFollowup.status == rules.FOLLOWUP_ACTIVE,
            CustomerFollowup.status.is_(None),
        ),
    ).all()
    times = [t for t in (_followup_time(row) for row in rows) if t is not None]
    latest = max(times) if times else None
    customer.last_followup_at = latest
    customer.last_followup_date = latest.date() if latest else None
    return latest


def _followup_choice(form):
    return (form.get(UPGRADE_CHOICE_FIELD) or "").strip().lower()


def _upgrade_signal(customer, content, actor):
    """R5-4 是否需要就「升级为意向」征求填写人确认。

    只有**有权改阶段**的填写人（主负责人 / 本部门经理 / 总经理）才提示；
    协办人虽可写进展但不得改阶段，直接按"不升级"处理（不提示、不落阶段）。
    """
    if not rules.has_upgrade_signal(content):
        return False
    if (customer.stage or STAGE_DEFAULT) in (rules.STAGE_INTENT, rules.STAGE_DEAL):
        return False            # 已是意向/成交，无需再提示升级
    from services import customer_stage_service as stage_svc
    return stage_svc.can_change_stage(customer, actor=actor)


def add_followup(customer, form, actor):
    """新增进展：R5-1 校验 → R5-2 填写人 → R5-4 升级确认 → 与阶段同事务写入。

    填写人（``user_id``）**恒为实际提交人**，绝不读表单里的 ``owner_id``
    （D50：过去表单可任选他人，等于替他人记名）。
    """
    way, content, next_at = _clean_followup_input(form)
    choice = _followup_choice(form)
    signal = _upgrade_signal(customer, content, actor)
    if signal and choice not in (UPGRADE_YES, UPGRADE_NO):
        # 提示与确认走表单参数：先不落库，由路由回显确认面板
        raise FollowupUpgradePrompt(
            "该进展属于「已洽谈/已报价/已打样」类，是否将客户升级为意向阶段？"
            "（V1.3 R5-4，由填写人确认）",
            {
                "way": way, "content": content,
                "next_at": next_at.strftime("%Y-%m-%d %H:%M"),
                "follow_date": (form.get("follow_date") or "").strip(),
            },
        )

    follow_date = parse_cn_date(form.get("follow_date")) or date.today()
    follow = CustomerFollowup(
        customer_id=customer.id,
        follow_date=follow_date,
        way=way,
        content=content,
        next_at=next_at,
        next_date=next_at.date(),          # 旧字段双写（AGENTS §6.4）
        user_id=getattr(actor, "id", None),   # R5-2：实际提交人
        owner_id=getattr(actor, "id", None),  # 旧「填写人」字段同步为同一人
        owner_name=user_name(getattr(actor, "id", None), ""),
        status=rules.FOLLOWUP_ACTIVE,
    )
    db.session.add(follow)
    db.session.flush()

    if signal and choice == UPGRADE_YES:
        # R5-4 确认升级：与进展**同一次提交**写阶段字段 + 阶段流水（§4.5）
        from services import customer_stage_service as stage_svc
        stage_svc.change_stage(
            customer, rules.STAGE_INTENT, actor,
            reason="填写「已洽谈/已报价/已打样」类进展，填写人确认升级为意向阶段"
                   "（V1.3 R5-4）",
            commit=False,
        )

    refresh_last_followup_times(customer)
    write_log("新增跟进", "客户", customer.id,
              f"跟进日期 {follow_date}；下次跟进 {next_at.date()}")
    db.session.commit()
    return follow


def _followup_perm(customer, follow, actor):
    """按角色算出删改权限（超管 / 同部门经理 / 本人）。"""
    from config import DEPT_MANAGER, SUPER_ADMIN

    role_name = getattr(getattr(actor, "role", None), "name", "")
    same_dept = bool(
        getattr(actor, "dept_id", None)
        and getattr(customer, "dept_id", None) == actor.dept_id
    )
    return rules.can_modify_followup(
        follow, customer, actor,
        is_super=role_name == SUPER_ADMIN,
        is_dept_admin=role_name == DEPT_MANAGER,
        same_dept=same_dept,
    )


# R5-5 更正/作废改为可配置授权点：管理角色天然可用，一线人员需管理员授予。
FOLLOWUP_ACTION_CODES = {
    "correct": PermissionCode.CUSTOMER_FOLLOWUP_CORRECT,
    "delete": PermissionCode.CUSTOMER_FOLLOWUP_VOID,
    "void": PermissionCode.CUSTOMER_FOLLOWUP_VOID,
}
FOLLOWUP_ACTION_LABELS = {"correct": "更正", "delete": "作废", "void": "作废"}


def _can_followup_action(customer, follow, actor, action, *, ctx=None):
    """服务端强制：角色基线 + 授权点双重校验，可授予也可收回。"""
    if action not in FOLLOWUP_ACTION_CODES:
        return False
    if not _followup_perm(customer, follow, actor):
        return False
    context = ctx or build_permission_context(actor)
    if context.role in (MANAGER, GM, SUPER):
        return True
    return context.has_grant(FOLLOWUP_ACTION_CODES[action])


def followup_editable_ids(customer, actor, followups, action="delete", *, ctx=None):
    """详情页用：哪些跟进记录可更正/作废（模板不重复算权限）。"""
    return {
        f.id for f in followups
        if _can_followup_action(customer, f, actor, action, ctx=ctx)
    }


def correct_followup(customer, fid, form, actor):
    """R5-5：更正进展 —— 追加一条更正版本，**保留原内容与更正原因**。

    原记录不被改写、不物理删除（可在时间轴上继续查到原内容）；新记录用
    ``corrected_from`` 指向原记录、``correction_reason`` 存更正原因，形成更正链。
    """
    follow = repo.get_followup(fid, customer.id)
    if follow is None:
        raise ValidationError("进展记录不存在")
    if (getattr(follow, "status", None)
            or rules.FOLLOWUP_ACTIVE) != rules.FOLLOWUP_ACTIVE:
        raise ValidationError("已作废的进展记录不能再更正（V1.3 R5-5）")
    if not _can_followup_action(customer, follow, actor, "correct"):
        raise ValidationError(
            "更正跟进需要「更正跟进记录」授权点；只有记录本人、客户责任人或部门经理"
            "在获得授权后可以更正，授权由管理员授予或收回"
        )

    reason = (form.get("correction_reason") or form.get("reason") or "").strip()
    if not reason:
        raise ValidationError("更正必须填写更正原因（V1.3 R5-5）")
    way, content, next_at = _clean_followup_input(form)
    if content == (follow.content or "").strip():
        raise ValidationError("更正后的内容与原内容相同，无需更正")

    corrected = CustomerFollowup(
        customer_id=customer.id,
        follow_date=follow.follow_date,
        way=way,
        content=content,
        next_at=next_at,
        next_date=next_at.date(),
        user_id=getattr(actor, "id", None),
        owner_id=getattr(actor, "id", None),
        owner_name=user_name(getattr(actor, "id", None), ""),
        corrected_from=follow.id,
        correction_reason=reason,
        status=rules.FOLLOWUP_ACTIVE,
    )
    db.session.add(corrected)
    db.session.flush()
    refresh_last_followup_times(customer)
    write_log("更正跟进", "客户", customer.id,
              f"更正 #{follow.id}（{follow.follow_date}）；原因：{reason}；"
              f"原内容「{follow.content}」→ 更正后「{content}」")
    db.session.commit()
    return corrected


def delete_followup(customer, fid, actor):
    """作废跟进记录（软删除）：仅本人 / 客户责任人 / 本部门经理 / 超管。

    不物理删除（R5-5 只允许更正/作废），保留 deleted_at / deleted_name 与操作日志，
    误删可追溯；作废后按剩余有效进展重算 ``last_followup_at``。
    """
    follow = repo.get_followup(fid, customer.id)
    if follow is None:
        return None
    if getattr(follow, "status", None) == rules.FOLLOWUP_DELETED:
        return follow
    if not _can_followup_action(customer, follow, actor, "delete"):
        raise ValidationError(
            "作废跟进需要「作废跟进记录」授权点；只有记录本人、客户责任人或部门经理"
            "在获得授权后可以作废，授权由管理员授予或收回"
        )
    follow.status = rules.FOLLOWUP_DELETED
    from datetime import datetime as _dt
    follow.deleted_at = _dt.now()
    follow.deleted_name = user_name(getattr(actor, "id", None), "")
    # 作废后按剩余有效进展重新计算（D16：last_followup_at 必须能回退）
    refresh_last_followup_times(customer)
    write_log("作废跟进", "客户", customer.id,
              f"{follow.follow_date} 的跟进记录（{follow.deleted_name}）")
    db.session.commit()
    return follow
