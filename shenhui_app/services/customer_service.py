"""客户应用服务：编排建档、编辑、联系人、跟进的完整用例。

规则在 domain/customer.py，存取在 repositories/customer_repo.py，
本层负责把"校验 → 查重 → 补默认值 → 写库 → 记日志 → 附件"串成一步。
"""
from datetime import date

from domain import customer as rules
from extensions import db
from models import Customer, CustomerContact, CustomerFollowup
from repositories import customer_repo as repo
from utils.audit import write_log
from utils.dateutil_cn import parse_cn_date
from utils.people import user_name


class ValidationError(Exception):
    """用例校验失败，携带给用户的提示与回填数据。"""

    def __init__(self, message, data=None):
        super().__init__(message)
        self.message = message
        self.data = data or {}


def build_customer(data, actor):
    """把表单字典组装成 Customer 实体，补齐负责人/部门/姓名快照。"""
    entity = Customer(**data)
    entity.status = rules.default_status(data.get("status"))
    entity.level = rules.normalize_level(data.get("level"), default=(data.get("level") or "B"))
    if not entity.owner_id:
        entity.owner_id = actor.id
    if not entity.owner_name:
        entity.owner_name = user_name(entity.owner_id)
    if not entity.dept_id:
        entity.dept_id = actor.dept_id
    # CRM 默认私有池；customer_type 未显式给出时按旧 type 字段推断
    if not entity.pool:
        entity.pool = "private"
    if not entity.customer_type:
        raw_type = (data.get("type") or "")
        mapping = {"企业": "enterprise", "个人": "individual",
                   "政府/事业单位": "government", "政府": "government"}
        entity.customer_type = mapping.get(raw_type, "enterprise" if raw_type else "")
    return entity


def create_customer(data, actor, save_files=None):
    """新增客户用例。返回 (customer, file_errors)。save_files 为可选附件回调。"""
    # 自定义字段：进库前先校验，避免主表写了才报错
    from services import custom_field_service as custom_fields
    raw_custom = data.pop("__custom__", None) or {}

    if not data.get("name"):
        raise ValidationError("客户名称必填", data)
    cf_fields = custom_fields.form_fields() if raw_custom else []
    cf_cleaned = custom_fields.clean_values(cf_fields, raw_custom)
    if not data.get("customer_no"):
        prefix = f"KH-{date.today().year}-"
        data["customer_no"] = rules.next_customer_no(repo.numbers_with_prefix(prefix))
    if repo.exists_by_no(data["customer_no"]):
        raise ValidationError("客户编号已存在", data)
    code = (data.get("credit_code") or "").strip()
    if repo.exists_by_credit_code(code):
        raise ValidationError("统一社会信用代码已存在，疑似重复建档", data)
    # CRM 三类查重（企业/个人/政府），全局唯一，命中即拦截
    from utils import customer_duplicate as dup
    dupes = dup.detect(data)
    if dupes:
        first = dupes[0]
        raise ValidationError(
            f"疑似重复客户：{first['name']}（{first['customer_no']}），不允许重复建档",
            dict(data, duplicate_candidates=dupes),
        )

    # 校验通过后再取开关：校验失败回填表单时仍能保住勾选状态
    also_supplier = bool(data.pop("also_supplier", False))
    customer = build_customer(data, actor)
    repo.add(customer)
    db.session.flush()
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


def update_customer(customer, data, actor, save_files=None):
    """编辑客户用例（不做编号唯一校验：编号创建后不可变）。

    客户改名/改信用代码后，历史合同不自动改写，只把快照标记为待核对；
    若客户同时是供应商，身份字段会同步到关联的供应商档案（同源要求）。
    """
    # 区分"表单明确没勾"与"调用方没传这个开关"，避免非表单路径误解除关联
    explicit = "also_supplier" in data
    also_supplier = bool(data.pop("also_supplier", False))
    from services import custom_field_service as custom_fields
    raw_custom = data.pop("__custom__", None) or {}
    if not data.get("name"):
        raise ValidationError("客户名称必填", data)
    cf_fields = custom_fields.form_fields() if raw_custom else []
    cf_cleaned = custom_fields.clean_values(cf_fields, raw_custom)
    old_identity = (customer.name or "", customer.credit_code or "")
    for key, value in data.items():
        setattr(customer, key, value)
    customer.level = rules.normalize_level(customer.level, default="B")
    if cf_cleaned:
        custom_fields.save_values(custom_fields.BIZ_CUSTOMER, customer.id,
                                  raw_custom, fields=cf_fields, cleaned=cf_cleaned)

    n_files, file_errors = (0, [])
    if save_files:
        n_files, file_errors = save_files(customer)

    new_identity = (customer.name or "", customer.credit_code or "")
    if old_identity != new_identity:
        from repositories import contract_repo
        stale = contract_repo.mark_snapshot_stale(customer_id=customer.id)
        if stale:
            write_log("主数据变更", "客户", customer.customer_no,
                      f"名称/信用代码变更，{stale} 份合同快照待核对")

    from services import party_service
    if also_supplier:
        party_service.ensure_supplier(customer, actor)
    elif explicit:
        link = getattr(customer, "party_link", None)
        if link is not None:
            party_service.unlink(link, actor)
    party_service.sync_to_supplier(customer)

    write_log("编辑", "客户", customer.customer_no, "修改客户档案")
    db.session.commit()
    return customer, n_files, file_errors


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


def add_followup(customer, form, actor):
    follow_date = parse_cn_date(form.get("follow_date")) or date.today()
    next_date = parse_cn_date(form.get("next_date"))
    owner_id = form.get("owner_id", type=int) or actor.id
    follow = CustomerFollowup(
        customer_id=customer.id,
        follow_date=follow_date,
        way=(form.get("way") or "").strip(),
        content=(form.get("content") or "").strip(),
        next_date=next_date,
        owner_id=owner_id,
        owner_name=user_name(owner_id),
        status=rules.FOLLOWUP_ACTIVE,
    )
    db.session.add(follow)
    # CRM：刷新最近进展日期，供 180 天预警与健康度快速计算
    from services import customer_health_service as health
    health.refresh_last_followup(customer)
    write_log("新增跟进", "客户", customer.id, f"跟进日期 {follow_date}")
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


def followup_editable_ids(customer, actor, followups):
    """详情页用：哪些跟进记录当前用户可以删（避免模板里重复算权限）。"""
    return {f.id for f in followups if _followup_perm(customer, f, actor)}


def delete_followup(customer, fid, actor):
    """作废跟进记录（软删除）：仅本人 / 客户责任人 / 本部门经理 / 超管。

    不物理删除，保留 deleted_at / deleted_name 与操作日志，误删可追溯。
    """
    follow = repo.get_followup(fid, customer.id)
    if follow is None:
        return None
    if getattr(follow, "status", None) == rules.FOLLOWUP_DELETED:
        return follow
    if not _followup_perm(customer, follow, actor):
        raise ValidationError("只有记录本人、客户责任人或部门经理可以删除该跟进记录")
    follow.status = rules.FOLLOWUP_DELETED
    from datetime import datetime as _dt
    follow.deleted_at = _dt.now()
    follow.deleted_name = user_name(getattr(actor, "id", None), "")
    # CRM：作废后回退到上一条有效进展重新计算天数
    from services import customer_health_service as health
    health.refresh_last_followup(customer)
    write_log("作废跟进", "客户", customer.id,
              f"{follow.follow_date} 的跟进记录（{follow.deleted_name}）")
    db.session.commit()
    return follow
