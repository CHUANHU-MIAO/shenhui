"""合同应用服务：登记/编辑/状态流转/作废/导入 的用例编排。

AI 识别链路：ai_ocr 只做"识别建议"，识别结果→字段的映射在本层，
人工确认后才写库；严禁 AI 直接写库（规划红线）。
"""
from datetime import date
from decimal import Decimal, InvalidOperation

from domain import contract as rules
from extensions import db
from models import Contract, User
from repositories import contract_repo as repo
from services.customer_service import ValidationError
from utils.audit import write_log
from utils.dateutil_cn import parse_cn_date
from utils.people import user_name


FORM_FIELDS = [
    "contract_no", "name", "customer_id", "counterparty", "type", "amount",
    "sign_date", "start_date", "end_date", "status", "region", "owner_id",
    "remark",
]


def _emit_created(contract):
    """阶段 6 事件钩子：通知/审计/AI 分析可订阅，异常不影响主流程。"""
    from domain.events import publish, CONTRACT_CREATED
    publish(CONTRACT_CREATED, {"contract_id": contract.id, "contract_no": contract.contract_no})


def _emit_status_changed(contract, old, target):
    from domain.events import publish, CONTRACT_STATUS_CHANGED
    publish(CONTRACT_STATUS_CHANGED, {
        "contract_id": contract.id, "from": old, "to": target,
    })


def parse_form(form):
    """把表单字段解析成实体可用的字典（表现层入参 → 服务层结构）。"""
    data = {k: (form.get(k) or "").strip() for k in FORM_FIELDS}
    data["customer_id"] = int(data["customer_id"]) if data["customer_id"].isdigit() else None
    data["owner_id"] = int(data["owner_id"]) if data["owner_id"].isdigit() else None
    data["amount"] = _to_float(data["amount"])
    for key in ("sign_date", "start_date", "end_date"):
        data[key] = parse_cn_date(data[key])
    return data


def _to_float(value):
    try:
        return float(value or 0)
    except (ValueError, TypeError):
        return 0.0


def check_duplicate(data, exclude_id=None):
    """查重：预筛候选 + 领域规则判定。"""
    candidates = repo.duplicate_candidates(
        data.get("contract_no", ""), data.get("name", ""),
        data.get("counterparty", ""),
    )
    if exclude_id is not None:
        candidates = [c for c in candidates if c.id != exclude_id]
    return rules.is_duplicate_candidate(
        data.get("contract_no", ""), data.get("name", ""),
        data.get("counterparty", ""), data.get("amount", 0),
        data.get("sign_date"), candidates,
    )


def _fill_defaults(contract, actor):
    contract.status = contract.status or "pending"
    if not contract.owner_id:
        contract.owner_id = actor.id
    if not contract.owner_name:
        contract.owner_name = user_name(contract.owner_id)
    if not contract.dept_id:
        contract.dept_id = actor.dept_id


def create_contract(data, actor, extra_info=None, force=False, save_files=None):
    """登记合同用例。返回 (contract, n_files, file_errors, dupes)。"""
    if not data.get("name"):
        raise ValidationError("合同名称必填", data)
    if not data.get("contract_no"):
        data["contract_no"] = rules.next_contract_no(
            repo.numbers_with_prefix(f"HT-{date.today().year}-")
        )
    dupes = check_duplicate(data)
    if dupes and not force:
        return None, 0, [], dupes
    if repo.exists_by_no(data["contract_no"]):
        raise ValidationError("合同编号已存在，请修改", data)

    contract = Contract(**data)
    contract.extra_info = (extra_info or "").strip() or None
    _fill_defaults(contract, actor)
    db.session.add(contract)
    db.session.flush()
    repo.add_status_log(contract.id, None, contract.status, actor.id, user_name())

    n_files, file_errors = (0, [])
    if save_files:
        n_files, file_errors = save_files(contract)

    write_log("登记", "合同", contract.contract_no, contract.name)
    db.session.commit()
    _emit_created(contract)
    return contract, n_files, file_errors, []


def update_contract(contract, data, actor, extra_info=None, force=False, save_files=None):
    """编辑合同用例。"""
    if not data.get("name"):
        raise ValidationError("合同名称必填", data)
    dupes = check_duplicate(data, exclude_id=contract.id)
    if dupes and not force:
        return None, 0, [], dupes
    for key, value in data.items():
        setattr(contract, key, value)
    if extra_info is not None:
        contract.extra_info = (extra_info or "").strip() or None
    if contract.owner_id:
        contract.owner_name = user_name(contract.owner_id, "")

    n_files, file_errors = (0, [])
    if save_files:
        n_files, file_errors = save_files(contract)

    write_log("编辑", "合同", contract.contract_no, "修改合同信息")
    db.session.commit()
    return contract, n_files, file_errors, []


def change_status(contract, target, actor):
    """状态流转用例：状态机校验 + 写日志。返回是否成功。"""
    if not rules.can_transition(contract.status, target):
        return False
    old = contract.status
    contract.status = target
    repo.add_status_log(contract.id, old, target, actor.id, user_name())
    write_log("状态流转", "合同", contract.contract_no,
              f"{rules.STATUS_LABELS.get(old, old)} → {rules.STATUS_LABELS.get(target, target)}")
    db.session.commit()
    _emit_status_changed(contract, old, target)
    return True


def void_contract(contract, reason, actor):
    contract.status = "terminated"
    contract.remark = (contract.remark or "") + "\n[作废] " + (reason or "")
    write_log("作废", "合同", contract.contract_no, reason or "")
    db.session.commit()


IMPORT_MAP = {
    "编号": "contract_no", "合同编号": "contract_no",
    "名称": "name", "合同名称": "name",
    "对方单位": "counterparty", "客户": "counterparty",
    "类型": "type", "金额（元）": "amount", "金额": "amount",
    "签订日": "sign_date", "到期日": "end_date",
    "起始日": "start_date", "状态": "status",
    "地区": "region", "责任人": "owner_name", "备注": "remark",
}


def import_row(mapped, actor, user_map):
    """导入单行：返回 (contract, error_message)。不提交，由调用方批量提交。"""
    if not mapped.get("name"):
        return None, "缺少合同名称"
    no = mapped.get("contract_no") or rules.next_contract_no(
        repo.numbers_with_prefix(f"HT-{date.today().year}-")
    )
    if repo.exists_by_no(no):
        return None, f"编号 {no} 已存在"
    sign = parse_cn_date(mapped.get("sign_date"))
    end = parse_cn_date(mapped.get("end_date"))
    status = rules.STATUS_REVERSE.get(mapped.get("status", ""), "active")
    contract = Contract(
        contract_no=no,
        name=mapped["name"],
        counterparty=mapped.get("counterparty", ""),
        type=mapped.get("type", ""),
        amount=_to_float(mapped.get("amount")),
        sign_date=sign,
        start_date=parse_cn_date(mapped.get("start_date")),
        end_date=end,
        status=status,
        region=mapped.get("region", ""),
        owner_id=user_map.get(mapped.get("owner_name", ""), actor.id),
        owner_name=mapped.get("owner_name") or actor.real_name,
        dept_id=actor.dept_id,
        remark=mapped.get("remark", ""),
    )
    db.session.add(contract)
    db.session.flush()
    repo.add_status_log(contract.id, None, status, actor.id, user_name())
    return contract, None
