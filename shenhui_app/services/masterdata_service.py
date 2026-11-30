"""主数据应用服务：把"对方单位"落到客户/供应商档案，并维护签约快照。

调用方：合同登记/编辑、CSV 导入、合同 OCR 核对保存。
原则：AI 与导入都只"建议"，建档发生在人工提交表单之后；建档只写识别到的字段，
缺什么由首页待办提醒补全，绝不凭空补值。
"""
from datetime import date, datetime

from domain import customer as customer_rules
from domain import masterdata, supplier as supplier_rules
from extensions import db
from models import Customer, Supplier
from repositories import customer_repo, supplier_repo
from utils.audit import write_log
from utils.people import user_name


def _index(role):
    if role == masterdata.PARTY_CUSTOMER:
        return customer_repo.name_index()
    if role == masterdata.PARTY_SUPPLIER:
        return supplier_repo.name_index()
    return []


def match_party(role, name):
    """按名称匹配档案：归一后完全同名优先；否则唯一包含关系视为命中。"""
    target = masterdata.name_key(name)
    if not target or not role:
        return None
    rows = _index(role)
    model = Customer if role == masterdata.PARTY_CUSTOMER else Supplier
    exact = [pid for pid, pname in rows if masterdata.name_key(pname) == target]
    if exact:
        return db.session.get(model, exact[0])
    fuzzy = [pid for pid, pname in rows if masterdata.same_party_name(pname, name)]
    if len(fuzzy) == 1:
        return db.session.get(model, fuzzy[0])
    return None


def _create_customer(name, actor, region="", credit_code="", source="合同识别"):
    customer = Customer(
        customer_no=customer_rules.next_customer_no(
            customer_repo.numbers_with_prefix(f"KH-{date.today().year}-")),
        name=name,
        credit_code=(credit_code or "").strip() or None,
        region=(region or "").strip() or None,
        status=customer_rules.CUSTOMER_STATUS_DEFAULT,
        owner_id=actor.id,
        owner_name=user_name(actor.id),
        dept_id=actor.dept_id,
    )
    db.session.add(customer)
    db.session.flush()
    write_log("自动建档", "客户", customer.customer_no, f"{name}（来源：{source}）")
    return customer


def _create_supplier(name, actor, region="", credit_code="", source="合同识别"):
    supplier = Supplier(
        supplier_no=supplier_rules.next_supplier_no(
            supplier_repo.numbers_with_prefix(f"GYS-{date.today().year}-")),
        name=name,
        credit_code=(credit_code or "").strip() or None,
        region=(region or "").strip() or None,
        status=supplier_rules.SUPPLIER_STATUS_DEFAULT,
        owner_id=actor.id,
        owner_name=user_name(actor.id),
        dept_id=actor.dept_id,
        data_source=source,
    )
    db.session.add(supplier)
    db.session.flush()
    write_log("自动建档", "供应商", supplier.supplier_no, f"{name}（来源：{source}）")
    return supplier


def ensure_party(role, name, actor, region="", credit_code="", source="合同识别", create=True):
    """取或建对方主体。返回 (party, created)；未匹配且不允许建档时返回 (None, False)。"""
    name = (name or "").strip()
    if not name or not role:
        return None, False
    party = match_party(role, name)
    if party is not None:
        return party, False
    if not create:
        return None, False
    if role == masterdata.PARTY_CUSTOMER:
        return _create_customer(name, actor, region, credit_code, source), True
    return _create_supplier(name, actor, region, credit_code, source), True


def freeze_snapshot(contract, force=False):
    """把当前对方主体写进合同快照。已有快照且未强制时保留签约时的值。"""
    role, party = masterdata.party_of(contract)
    if party is None:
        return False
    if contract.party_snapshot and not force:
        return False
    contract.party_snapshot = masterdata.dump_snapshot(
        masterdata.build_snapshot(role, party)
    )
    contract.snapshot_at = datetime.now()
    contract.snapshot_stale = False
    return True
