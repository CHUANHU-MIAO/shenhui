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
    return entity


def create_customer(data, actor, save_files=None):
    """新增客户用例。返回 (customer, file_errors)。save_files 为可选附件回调。"""
    if not data.get("name"):
        raise ValidationError("客户名称必填", data)
    if not data.get("customer_no"):
        prefix = f"KH-{date.today().year}-"
        data["customer_no"] = rules.next_customer_no(repo.numbers_with_prefix(prefix))
    if repo.exists_by_no(data["customer_no"]):
        raise ValidationError("客户编号已存在", data)
    code = (data.get("credit_code") or "").strip()
    if repo.exists_by_credit_code(code):
        raise ValidationError("统一社会信用代码已存在，疑似重复建档", data)

    customer = build_customer(data, actor)
    repo.add(customer)
    db.session.flush()

    n_files, file_errors = (0, [])
    if save_files:
        n_files, file_errors = save_files(customer)

    write_log("登记", "客户", customer.customer_no, customer.name)
    db.session.commit()
    from domain.events import publish, CUSTOMER_CREATED
    publish(CUSTOMER_CREATED, {"customer_id": customer.id, "customer_no": customer.customer_no})
    return customer, n_files, file_errors


def update_customer(customer, data, actor, save_files=None):
    """编辑客户用例（不做编号唯一校验：编号创建后不可变）。"""
    if not data.get("name"):
        raise ValidationError("客户名称必填", data)
    for key, value in data.items():
        setattr(customer, key, value)
    customer.level = rules.normalize_level(customer.level, default="B")

    n_files, file_errors = (0, [])
    if save_files:
        n_files, file_errors = save_files(customer)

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
    )
    db.session.add(follow)
    write_log("新增跟进", "客户", customer.id, f"跟进日期 {follow_date}")
    db.session.commit()
    return follow


def delete_followup(customer, fid):
    follow = repo.get_followup(fid, customer.id)
    if follow:
        db.session.delete(follow)
        write_log("删除跟进", "客户", customer.id, str(follow.follow_date))
        db.session.commit()
    return follow
