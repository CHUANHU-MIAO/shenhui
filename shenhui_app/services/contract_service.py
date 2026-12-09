"""合同应用服务：登记/编辑/状态流转/作废/导入 的用例编排。

AI 识别链路：ai_ocr 只做"识别建议"，识别结果→字段的映射在本层，
人工确认后才写库；严禁 AI 直接写库（规划红线）。
"""
from datetime import date

from domain import contract as rules
from domain import masterdata
from extensions import db
from models import Contract, Customer, Supplier, User
from repositories import contract_repo as repo
from services import masterdata_service
from services.customer_service import ValidationError
from utils.audit import write_log
from utils import money
from utils.dateutil_cn import parse_cn_date
from utils.people import user_name


FORM_FIELDS = [
    "contract_no", "name", "customer_id", "supplier_id", "counterparty", "type", "amount",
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
    for key in ("customer_id", "supplier_id", "owner_id"):
        data[key] = int(data[key]) if data[key].isdigit() else None
    data["amount"] = money.to_decimal(data["amount"])
    for key in ("sign_date", "start_date", "end_date"):
        data[key] = parse_cn_date(data[key])
    # 自定义字段（键名 cf_0001 形式）原样带上，由服务层按字段定义校验与清洗。
    # 单独放在 __custom__ 里，不混进 Contract(**data)。
    data["__custom__"] = {k: v for k, v in form.items() if k.startswith("cf")}
    return data


def _amount(value):
    """金额归一为 Decimal（精确到分）；无法解析时按 0 处理，校验交给业务规则。"""
    return money.to_decimal(value)


def _chosen_party(role, data):
    """按下拉选择取档案：销售合同取客户，采购合同取供应商。

    软删校验：只要不是采购合同（类型为空时也算未定），提交了 customer_id 就必须
    复核——采购合同的表单里可能残留 customer_id，不能在供应商合同上误伤（D17）。
    """
    if role != masterdata.PARTY_SUPPLIER and data.get("customer_id"):
        customer = db.session.get(Customer, data["customer_id"])
        if customer is not None and customer.is_deleted:
            raise ValidationError("所选客户已删除，请重新选择有效客户", data)
        if role == masterdata.PARTY_CUSTOMER:
            return customer
    if role == masterdata.PARTY_SUPPLIER and data.get("supplier_id"):
        return db.session.get(Supplier, data["supplier_id"])
    return None


def resolve_party(data, actor, create=False, source="合同登记"):
    """按合同类型确定对方主体，并回填对方单位与地区。

    - 已选档案：直接使用；
    - 未选：按对方单位名称匹配档案，create=True 时匹配不到就建档（导入 / OCR 路径）；
    - 类型未定：客户、供应商两边都尝试匹配，命中哪个算哪个。
    返回 (role, party, created)。
    """
    role = masterdata.party_role(data.get("type"))
    party = _chosen_party(role, data)
    created = False
    if party is None:
        names = masterdata.split_party_names(data.get("counterparty"))
        # 多个签约方时只做匹配、不自动建档：主数据要求一个档案对应一个主体
        allow_create = create and len(names) == 1
        roles = [role] if role else [masterdata.PARTY_CUSTOMER, masterdata.PARTY_SUPPLIER]
        for candidate_role in roles:
            for name in names:
                party, made = masterdata_service.ensure_party(
                    candidate_role, name, actor, region=data.get("region") or "",
                    source=source, create=allow_create,
                )
                if party is not None:
                    role, created = candidate_role, made
                    break
            if party is not None:
                break
    if party is not None:
        data["customer_id"] = party.id if role == masterdata.PARTY_CUSTOMER else None
        data["supplier_id"] = party.id if role == masterdata.PARTY_SUPPLIER else None
        typed = (data.get("counterparty") or "").strip()
        # 对方单位是"合同上的签约主体写法"，属法律文本：用户明确写了别的写法（旧名、
        # 项目名、别名）就保留；没填或只是同一主体的简称/全角写法时统一成档案全称。
        if not typed or masterdata.same_party_name(typed, party.name):
            data["counterparty"] = party.name
        if not (data.get("region") or "").strip():
            data["region"] = party.region or ""
    return role, party, created


def validate_party(data):
    """对方主体至少要有一个来源：选了档案，或填了对方单位（后者会自动建档）。

    不再强制"销售合同必须挂客户档案"：登记时经常是第一次合作，
    要求先跑去建档再回来登记会把录入口堵住。改为填了名称就自动建档，
    缺的字段由首页「资料待补全」待办提醒补——入口宽松，数据不丢。
    """
    if not (
        data.get("customer_id") or data.get("supplier_id")
        or (data.get("counterparty") or "").strip()
    ):
        raise ValidationError("请填写对方单位，或选择客户/供应商档案", data)


def check_duplicate(data, exclude_id=None):
    """查重：预筛候选 + 领域规则判定。主体按外键判定，改名后仍能命中。"""
    candidates = repo.duplicate_candidates(
        data.get("contract_no", ""), data.get("name", ""),
        data.get("counterparty", ""),
        customer_id=data.get("customer_id"), supplier_id=data.get("supplier_id"),
    )
    if exclude_id is not None:
        candidates = [c for c in candidates if c.id != exclude_id]
    return rules.is_duplicate_candidate(
        data.get("contract_no", ""), data.get("name", ""),
        data.get("counterparty", ""), data.get("amount", 0),
        data.get("sign_date"), candidates,
        customer_id=data.get("customer_id"), supplier_id=data.get("supplier_id"),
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
    # 自定义字段先校验：不合法的取值不能留下半条自动建档记录
    from services import custom_field_service as custom_fields
    raw_custom = data.pop("__custom__", None) or {}
    if not data.get("name"):
        raise ValidationError("合同名称必填", data)
    cf_fields = custom_fields.form_fields(custom_fields.BIZ_CONTRACT) if raw_custom else []
    cf_cleaned = custom_fields.clean_values(cf_fields, raw_custom)
    # 未选档案但填了对方单位时自动建档（名称已存在则直接关联，不重复建）
    resolve_party(data, actor, create=True, source="合同登记")
    validate_party(data)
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
    if cf_cleaned:
        custom_fields.save_values(custom_fields.BIZ_CONTRACT, contract.id,
                                  raw_custom, fields=cf_fields, cleaned=cf_cleaned)
    masterdata_service.freeze_snapshot(contract, force=True)
    repo.add_status_log(contract.id, None, contract.status, actor.id, user_name())

    n_files, file_errors = (0, [])
    if save_files:
        n_files, file_errors = save_files(contract)

    write_log("登记", "合同", contract.contract_no, contract.name)
    db.session.commit()
    _emit_created(contract)
    return contract, n_files, file_errors, []


def update_contract(contract, data, actor, extra_info=None, force=False, save_files=None):
    """编辑合同用例。对方主体变了才重签快照，否则保留签约时的值。"""
    from services import custom_field_service as custom_fields
    raw_custom = data.pop("__custom__", None) or {}
    if not data.get("name"):
        raise ValidationError("合同名称必填", data)
    cf_fields = custom_fields.form_fields(custom_fields.BIZ_CONTRACT) if raw_custom else []
    cf_cleaned = custom_fields.clean_values(cf_fields, raw_custom)
    old_party = (contract.customer_id, contract.supplier_id)
    resolve_party(data, actor, create=True, source="合同编辑")
    validate_party(data)
    dupes = check_duplicate(data, exclude_id=contract.id)
    if dupes and not force:
        return None, 0, [], dupes
    for key, value in data.items():
        setattr(contract, key, value)
    if cf_cleaned:
        custom_fields.save_values(custom_fields.BIZ_CONTRACT, contract.id,
                                  raw_custom, fields=cf_fields, cleaned=cf_cleaned)
    if extra_info is not None:
        contract.extra_info = (extra_info or "").strip() or None
    if contract.owner_id:
        contract.owner_name = user_name(contract.owner_id, "")

    new_party = (contract.customer_id, contract.supplier_id)
    masterdata_service.freeze_snapshot(contract, force=(old_party != new_party))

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
        amount=_amount(mapped.get("amount")),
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
    # 导入时按类型把对方单位落到客户/供应商档案，匹配不到则自动建档（信息不全进首页待办）
    party_data = {
        "type": contract.type, "counterparty": contract.counterparty,
        "region": contract.region, "customer_id": None, "supplier_id": None,
    }
    resolve_party(party_data, actor, create=True, source="合同导入")
    contract.customer_id = party_data["customer_id"]
    contract.supplier_id = party_data["supplier_id"]
    if party_data["counterparty"]:
        contract.counterparty = party_data["counterparty"]
    if not contract.region:
        contract.region = party_data["region"]

    db.session.add(contract)
    db.session.flush()
    masterdata_service.freeze_snapshot(contract, force=True)
    repo.add_status_log(contract.id, None, status, actor.id,
                        user_name(actor.id, actor.real_name))
    return contract, None
