"""客户资产流转服务：移交 / 释放 / 认领 / 锁定 / 解锁。

池状态语义（V1.3 §5.4 / §5.5 / §5.6，D5 修复）
----------------------------------------------
* ``customers.pool_status`` 是唯一权威（``private / public / locked``）；
  旧 ``pool`` 由模型钩子单向双写，本层不再读写旧字段。
* ``claim_status`` 只存认领审批的固定枚举（``domain.customer_pool`` 常量），
  绝不再承载「总经理锁定」；历史字面量统一转写为 ``pool_status='locked'``。
* 释放原因**必须**是表 5-4 的字典编码（R2-8），写入 ``customer.release_reason``；
  池内分区不落物理表，由 ``domain.customer_pool`` 按原因归类映射。
* 释放即清空主负责人与协办关系并写归属变更流水（R2-8）；
  移交默认保留协办关系，可显式要求同时清空（R3-4）。

并发与事务
----------
* 每个动作先 ``SELECT ... FOR UPDATE`` 锁客户行，改字段 → 写流水 → 单事务提交；
* 认领另有 ``customer_claims`` 部分唯一索引 ``ux_customer_claims_pending``
  在数据库层兜底 R2-2，冲突转成「已有同事申请中」的业务提示；
* 认领审批先锁认领单（幂等，防重复审批），再复查客户仍是 public 且无归属，
  防止审批期间客户已被他人认领/移交/锁定而覆盖归属；
* R2-5 驳回冷却期：``claim`` 发起时按 ``customer_claims`` 的库里裁决时间戳
  （``approved_at``，缺失回退 ``submitted_at``）判定同一申请人同一客户
  是否仍在冷却期内，天数读系统设置 ``crm_claim_cooldown_days``（默认 7，0 = 不设）；
  ``approve_claim`` 驳回时写裁决时间并把冷却依据写进归属流水备注。

调用方负责权限校验（``utils.customer_scope``），本层只保证数据一致性、
状态机合法性与语义正确。
"""
from datetime import datetime, timedelta

from flask_login import current_user
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from domain import customer_pool as pool_rules
from extensions import db
from models import (Customer, CustomerClaim, CustomerCoOwner, CustomerTransfer,
                     User, get_setting)
from utils.audit import write_log
from utils.people import user_name

# 流转动作常量（写入 customer_transfers.action，禁止散落字面量）
ACTION_TRANSFER = "transfer"
ACTION_RELEASE = "release"
ACTION_CLAIM = "claim"
ACTION_CLAIM_REJECT = "claim_reject"
ACTION_LOCK = "lock"
ACTION_UNLOCK = "unlock"

# R2-5 认领冷却期：系统设置键 + 基线默认值（AGENTS §2.7 配置优先，禁止硬编码在页面）。
CLAIM_COOLDOWN_SETTING = "crm_claim_cooldown_days"
CLAIM_COOLDOWN_DEFAULT_DAYS = 7


def claim_cooldown_days() -> int:
    """R2-5 驳回后重复认领的冷却天数（系统设置 ``crm_claim_cooldown_days``）。

    默认 7 天；``0`` 表示不设冷却（配置即生效）；非法值回退默认值（fail-safe 偏保守）。
    """
    raw = get_setting(CLAIM_COOLDOWN_SETTING, str(CLAIM_COOLDOWN_DEFAULT_DAYS))
    try:
        days = int(str(raw).strip())
    except (TypeError, ValueError):
        return CLAIM_COOLDOWN_DEFAULT_DAYS
    return days if days >= 0 else CLAIM_COOLDOWN_DEFAULT_DAYS


class TransferError(Exception):
    """流转用例失败：调用方转成 flash / 400，不暴露内部异常。"""


def _actor_id(actor=None):
    actor = actor or current_user
    return getattr(actor, "id", None)


def _fail(message):
    """失败退出：先回滚（释放 FOR UPDATE 行锁），再抛业务错误。"""
    db.session.rollback()
    raise TransferError(message)


def _locked_customer(customer_id):
    """行锁取客户：整个动作期间该客户行被本事务独占，并发动作串行化。"""
    return (
        db.session.query(Customer)
        .filter(Customer.id == customer_id)
        .with_for_update()
        .one_or_none()
    )


def _locked_claim(claim_id):
    """行锁取认领单：第二次审批会读到已处理状态，从而被幂等拦截。"""
    return (
        db.session.query(CustomerClaim)
        .filter(CustomerClaim.id == claim_id)
        .with_for_update()
        .one_or_none()
    )


def _log(customer, action, from_user, to_user, operator, reason="", source="manual",
         note=None, from_dept_id=None, to_dept_id=None):
    """写归属变更流水（只增不改）。

    ``reason``：释放/移交/锁定/解锁存字典编码（机器可读、可聚合）；
    ``note`` 存人可读备注。
    """
    row = CustomerTransfer(
        customer_id=customer.id,
        from_user_id=getattr(from_user, "id", None),
        from_user_name=getattr(from_user, "real_name", None) or (from_user or ""),
        to_user_id=getattr(to_user, "id", None) if isinstance(to_user, User) else None,
        to_user_name=(to_user.real_name if isinstance(to_user, User) else (to_user or "") or None),
        operator_id=getattr(operator, "id", None),
        operator_name=user_name(getattr(operator, "id", None)),
        action=action,
        reason=reason or None,
        note=note or None,
        from_dept_id=from_dept_id,
        to_dept_id=to_dept_id,
        source=source,
    )
    db.session.add(row)
    return row


def _clear_coowners(customer, actor):
    """解除全部有效协办关系（释放/R2-8；移交时按 R3-4 可选）。

    协办关系表只软失效（status='removed'），保留 added/removed 审计字段。
    """
    rows = (
        db.session.query(CustomerCoOwner)
        .filter(
            CustomerCoOwner.customer_id == customer.id,
            CustomerCoOwner.status == "active",
        )
        .all()
    )
    now = datetime.now()
    for row in rows:
        row.status = "removed"
        row.removed_by = _actor_id(actor)
        row.removed_at = now
    return len(rows)


def _set_status(customer, target):
    """按状态机改池状态；非法转移转成 :class:`TransferError`。"""
    try:
        pool_rules.ensure_transition(customer.pool_status, target)
    except pool_rules.PoolRuleError as exc:
        return _fail(str(exc))
    customer.pool_status = target


def _require_dictionary_reason(value, dictionary, label):
    """选填字典校验：空 → ""；合法 → 编码；非法 → :class:`TransferError`。"""
    code = pool_rules.normalize_optional_reason(value, dictionary)
    if code is None:
        raise TransferError(f"{label}原因必须是字典中的编码，收到 {value!r}")
    return code


def _last_rejected_decision_at(customer_id, claimant_id):
    """同一申请人同一客户最近一次**驳回**的裁决时间（R2-5 冷却期判定依据）。

    依据选 ``customer_claims`` 的**库内时间戳**，不做内存/时间字符串比较：
    :func:`approve_claim` 在驳回的同一事务里写 ``approved_at = now()``
    （该列同时承载通过/驳回的裁决时间；模型没有独立的 ``decided_at``，
    本波不允许改 ``models.py``），历史行缺失时回退 ``submitted_at``
    （驳回必然晚于提交，回退偏保守）。返回 None = 该申请人从未被驳回。
    """
    decision = func.coalesce(CustomerClaim.approved_at, CustomerClaim.submitted_at)
    return (
        db.session.query(func.max(decision))
        .filter(
            CustomerClaim.customer_id == customer_id,
            CustomerClaim.claimant_id == claimant_id,
            CustomerClaim.status == "rejected",
        )
        .scalar()
    )


def transfer(customer, to_user, actor=None, reason="", note="", source="manual",
             clear_coowners=False):
    """独占转移：owner_id 从原持有人改为 to_user，原持有人立即失去权限。

    R3-6：移交**必须**选择原因并填写备注；原因取
    ``domain.customer_pool.TRANSFER_REASONS`` 编码（V1.3 未给出编码表，
    本波按交接归因收敛，待 Lead 确认）。
    R3-4：``clear_coowners=True`` 时同时解除协办关系，默认保留。
    """
    actor = actor or current_user
    reason_code = _require_dictionary_reason(reason, pool_rules.TRANSFER_REASONS, "移交")
    if not reason_code:
        raise TransferError("移交必须选择原因（V1.3 R3-6）")
    note_text = (note or "").strip()
    if not note_text:
        raise TransferError("移交必须填写备注（V1.3 R3-6）")

    customer = _locked_customer(customer.id)
    if customer is None:
        return _fail("客户不存在")
    if customer.pool_status != pool_rules.PRIVATE:
        return _fail("只有私有客户可以移交，公共池客户请先认领")
    if to_user is None or getattr(to_user, "id", None) == customer.owner_id:
        return _fail("接收人不能是原持有人")

    from_user = customer.owner
    old_name = customer.owner_name
    old_dept_id = customer.dept_id
    customer.owner_id = to_user.id
    customer.owner_name = to_user.real_name
    # 跨部门移交时同步部门，保证新持有人的数据范围能覆盖。R3-3（V1.3:511/662）
    # 要求「主负责人与归属部门同事务更新」，因此**无条件**取接收人部门：
    # 接收人没有部门时归属部门随之为空（最小可见：只有本人/总经理能看到），
    # 不能沿用原部门——那会让原部门经理继续管辖别人的客户（D66 同类）。
    customer.dept_id = to_user.dept_id
    # 私有客户不再挂释放原因（§5.6 三字段共同表达池内状态）
    customer.release_reason = None
    cleared = _clear_coowners(customer, actor) if clear_coowners else 0
    _log(customer, ACTION_TRANSFER, from_user, to_user, actor, reason_code, source,
         note_text, old_dept_id, customer.dept_id)
    write_log("客户移交", "客户", customer.customer_no,
              f"{old_name or '—'} → {to_user.real_name}"
              + (f"（同时解除 {cleared} 名协办）" if cleared else ""),
              operator=user_name(_actor_id(actor)))
    db.session.commit()
    return customer


def release(customer, actor=None, reason="", note="", source="manual"):
    """释放到公共池：清空绑定与协办关系，写释放原因编码（R2-8）。"""
    actor = actor or current_user
    try:
        reason_code = pool_rules.require_release_reason(reason)
    except pool_rules.PoolRuleError as exc:
        raise TransferError(str(exc)) from None

    customer = _locked_customer(customer.id)
    if customer is None:
        return _fail("客户不存在")
    if customer.pool_status != pool_rules.PRIVATE:
        return _fail("该客户不在私有池，无需释放")
    _set_status(customer, pool_rules.PUBLIC)

    from_user = customer.owner
    old_dept_id = customer.dept_id
    customer.owner_id = None
    customer.owner_name = None
    # D66：释放即回到「无归属」——归属部门一起清，否则会出现「无主负责人却有归属部门」，
    # 且原部门经理仍能按 dept_id 匹配到该客户（与 §5.1「公共池仅开放名称与地区」相悖）。
    # 原部门已在下面写进 customer_transfers.from_dept_id，审计不丢。
    customer.dept_id = None
    customer.claim_status = pool_rules.CLAIM_STATUS_NONE
    customer.release_reason = reason_code
    cleared = _clear_coowners(customer, actor)
    _log(customer, ACTION_RELEASE, from_user, None, actor, reason_code, source,
         note or (f"释放原因：{pool_rules.release_reason_label(reason_code)}"
                  + (f"；解除 {cleared} 名协办" if cleared else "")),
         old_dept_id, None)
    write_log("客户释放", "客户", customer.customer_no,
              f"释放到公共客户池（原因 {reason_code}"
              f"{'，解除 %d 名协办' % cleared if cleared else ''}）",
              operator=user_name(_actor_id(actor)))
    db.session.commit()
    return customer


def lock(customer, actor=None, reason=""):
    """总经理锁定公共客户：从公共池列表消失，员工完全看不到。

    池状态走 ``pool_status='locked'``（D5）；``claim_status`` 不再承载锁定。
    """
    actor = actor or current_user
    reason_code = _require_dictionary_reason(reason, pool_rules.LOCK_REASONS, "锁定")
    customer = _locked_customer(customer.id)
    if customer is None:
        return _fail("客户不存在")
    _set_status(customer, pool_rules.LOCKED)
    # D66：锁定只能来自公共池（状态机里 private → locked 非法），锁定态同样「无归属」。
    # 正常路径上公共池客户的 dept_id 已为空，这里清的是 0007 之前的历史残留，
    # 否则「锁定客户带部门」会与 release/unlock 的同口径自相矛盾。
    customer.dept_id = None
    _log(customer, ACTION_LOCK, customer.owner, None, actor, reason_code)
    write_log("锁定公共客户", "客户", customer.customer_no,
              reason_code or pool_rules.POOL_STATUS_LABELS[pool_rules.LOCKED],
              operator=user_name(_actor_id(actor)))
    db.session.commit()
    return customer


def unlock(customer, actor=None, reason=""):
    """解除总经理锁定，客户重新出现在公共池（locked → public）。"""
    actor = actor or current_user
    reason_code = _require_dictionary_reason(reason, pool_rules.LOCK_REASONS, "解锁")
    customer = _locked_customer(customer.id)
    if customer is None:
        return _fail("客户不存在")
    if customer.pool_status != pool_rules.LOCKED:
        return _fail("该客户未被总经理锁定")
    _set_status(customer, pool_rules.PUBLIC)
    # D66：解锁回到公共池 = 仍无归属，归属部门一起清。锁定客户在状态机里只能来自
    # 公共池（private → locked 非法），正常路径上 dept_id 本就为空；这里清的是
    # 0007 之前的历史残留，避免「解锁后又出现 public + 有部门」。
    customer.dept_id = None
    _log(customer, ACTION_UNLOCK, None, None, actor, reason_code)
    write_log("解锁公共客户", "客户", customer.customer_no,
              reason_code or "解除锁定", operator=user_name(_actor_id(actor)))
    db.session.commit()
    return customer


def claim(customer, claimant, actor=None):
    """员工认领公共客户：生成待审批认领单，客户仍是公共池（认领态待审批）。

    R2-2：同一客户同一时间只允许一个有效认领申请——服务层先查 pending 并给出
    「已有同事申请中」，数据库部分唯一索引兜底并发窗口。
    """
    actor = actor or current_user
    customer = _locked_customer(customer.id)
    if customer is None:
        return _fail("客户不存在")
    if customer.pool_status != pool_rules.PUBLIC:
        return _fail("只有公共池客户可以认领")
    if not pool_rules.is_claimable_reason(customer.release_reason):
        # §5.5：无效客户仍可被认领；「归档」（CLOSED 客户停业或转产）不进公共池
        # 列表、也不参与认领（服务端强制，不靠前端隐藏按钮）。
        return _fail("该客户已归档（CLOSED 停业或转产），不参与认领")
    # D32 / R4-1：认领入口与录入、批量导入共用同一查重校验服务（§7.1 三个入口）。
    # 位置：行锁与存在性/池状态检查之后（先判"这条能不能认领"，不因为不可认领的
    # 行而多暴露重复档案信息），任何写库之前。本判定只做 SELECT，不取新锁，
    # 不改变 W4a 的行锁与 pending 复查顺序。
    from utils import customer_duplicate as duplicate

    hits = duplicate.claim_blockers(customer)
    if hits:
        first = hits[0]
        return _fail(
            f"疑似重复客户：{first['name']}（{first['customer_no']}），"
            f"命中「{first['dimension_label']}」。请先处理该档案：已删除可申请恢复、"
            "在公共池可申请认领，不允许认领本档案造成重复建档")
    if customer.claim_status == pool_rules.CLAIM_STATUS_PENDING:
        return _fail("已有同事申请中，不能重复认领")
    pending = (
        db.session.query(CustomerClaim)
        .filter_by(customer_id=customer.id, status="pending")
        .first()
    )
    if pending:
        return _fail("已有同事申请中，不能重复认领")

    # R2-5：驳回后同一申请人在冷却期内不可重复认领同一客户（天数可配置，0 = 不设冷却）。
    # 只按 (客户, 申请人) 判定，因此**别人**在该客户上不受此人冷却期影响。
    cooldown = claim_cooldown_days()
    if cooldown:
        last_rejected_at = _last_rejected_decision_at(customer.id, claimant.id)
        if last_rejected_at is not None and last_rejected_at > datetime.now() - timedelta(days=cooldown):
            until = (last_rejected_at + timedelta(days=cooldown)).strftime("%Y-%m-%d")
            return _fail(
                f"该客户的认领申请曾被驳回，{cooldown} 天内不可重复认领"
                f"（可再次认领日期：{until}；冷却天数见系统设置 "
                f"{CLAIM_COOLDOWN_SETTING}，当前 {cooldown}）"
            )

    customer.claim_status = pool_rules.CLAIM_STATUS_PENDING
    approver = None
    dept_id = getattr(claimant, "dept_id", None)
    if dept_id:
        approver = User.query.filter_by(
            dept_id=dept_id, is_dept_manager=True, status="启用").first()
    claim_row = CustomerClaim(
        customer_id=customer.id,
        claimant_id=claimant.id,
        claimant_name=claimant.real_name,
        approver_id=getattr(approver, "id", None),
        approver_name=approver.real_name if approver else None,
        status="pending",
    )
    db.session.add(claim_row)
    _log(customer, ACTION_CLAIM, None, claimant, actor, "",
         "manual", "员工认领公共客户")
    write_log("认领公共客户", "客户", customer.customer_no,
              f"{claimant.real_name} 认领，待审批",
              operator=user_name(_actor_id(actor)))
    try:
        db.session.commit()
    except IntegrityError:
        # 并发窗口：部分唯一索引 ux_customer_claims_pending 拦下第二条 pending
        db.session.rollback()
        raise TransferError("已有同事申请中，不能重复认领") from None
    return claim_row


def approve_claim(claim_row, approved, actor=None, opinion=""):
    """审批认领：通过 → 绑定给认领人转私有；驳回 → 回公共池。

    幂等：先锁认领单，状态不是 pending 直接拒绝（防重复审批）。
    复查（#16）：通过前必须确认客户仍是 public 且无归属，否则拒绝，
    避免审批期间客户已被他人认领/移交/锁定而覆盖归属。
    """
    actor = actor or current_user
    row = _locked_claim(claim_row.id)
    if row is None:
        return _fail("认领单不存在")
    if row.status != "pending":
        return _fail("该认领单已处理，不能重复审批")

    customer = _locked_customer(row.customer_id)
    if customer is None:
        return _fail("客户不存在")
    claimant = db.session.get(User, row.claimant_id)

    if approved:
        if customer.pool_status != pool_rules.PUBLIC or customer.owner_id is not None:
            return _fail(
                "客户已不在可认领的公共池状态（已被认领/移交/锁定），审批通过被拒绝")
        _set_status(customer, pool_rules.PRIVATE)
        customer.owner_id = claimant.id
        customer.owner_name = claimant.real_name
        # 归属部门取**认领人**所在部门。此前写成 `claimant.dept_id or customer.dept_id`，
        # 在「释放保留 dept_id」的旧口径下，认领人没有部门时会静默继承原部门，
        # 造成「主负责人是他、归属部门却是原部门」的不一致（D66 的连带缺陷）。
        customer.dept_id = claimant.dept_id
        customer.claim_status = pool_rules.CLAIM_STATUS_NONE
        customer.release_reason = None
        # R3-3 / AGENTS §2.6：归属变更必须留痕——认领通过把客户从「无归属」变成
        # 「认领人持有」，to_dept_id 一并写进流水，便于按部门回溯归属（D66 补强）。
        _log(customer, ACTION_CLAIM, None, claimant, actor, "", "manual",
             "认领审批通过", None, customer.dept_id)
        msg = "认领通过，客户已转为私有"
    else:
        customer.claim_status = pool_rules.CLAIM_STATUS_NONE
        cooldown = claim_cooldown_days()
        basis = (
            f"该申请人 {cooldown} 天内不可重复认领（R2-5，系统设置 "
            f"{CLAIM_COOLDOWN_SETTING}）" if cooldown
            else f"未设认领冷却期（{CLAIM_COOLDOWN_SETTING}=0，R2-5 可配置）"
        )
        _log(customer, ACTION_CLAIM_REJECT, claimant, None, actor, "", "manual",
             f"认领驳回，退回公共池；{basis}")
        msg = "认领被驳回，客户已退回公共池"

    row.status = "approved" if approved else "rejected"
    row.opinion = opinion or None
    row.approver_id = row.approver_id or _actor_id(actor)
    row.approver_name = row.approver_name or user_name(_actor_id(actor))
    # 裁决时间：通过/驳回都写 approved_at（模型没有独立的 decided_at 列，本波不改
    # models.py）；R2-5 冷却期就以此库内时间戳为唯一判定依据。
    row.approved_at = datetime.now()
    write_log("审批认领", "客户", customer.customer_no, msg,
              operator=user_name(_actor_id(actor)))
    db.session.commit()
    return row


def batch_release(from_user, actor=None, reason="", note="", customer_ids=None):
    """批量释放某人名下全部私有客户到公共池（离职一键释放）。

    R2-8：原因必填且必须是表 5-4 编码（#10：去掉旧的硬编码「离职批量释放」）。
    批量事务边界与逐条失败明细（清单 #28/#29）属 W6，本波保持单事务。
    """
    actor = actor or current_user
    try:
        reason_code = pool_rules.require_release_reason(reason)
    except pool_rules.PoolRuleError as exc:
        raise TransferError(str(exc)) from None

    query = Customer.query.filter(
        Customer.owner_id == from_user.id,
        Customer.pool_status == pool_rules.PRIVATE,
        Customer.is_deleted.is_(False),
    )
    if customer_ids:
        query = query.filter(Customer.id.in_(customer_ids))
    customers = query.with_for_update().all()
    released = 0
    for customer in customers:
        from_user_obj = customer.owner
        old_dept_id = customer.dept_id
        customer.owner_id = None
        customer.owner_name = None
        # D66：与单条 release 同口径——释放即无归属，部门一并清（原值写入归属流水）
        customer.dept_id = None
        customer.claim_status = pool_rules.CLAIM_STATUS_NONE
        customer.release_reason = reason_code
        customer.pool_status = pool_rules.PUBLIC
        cleared = _clear_coowners(customer, actor)
        _log(customer, ACTION_RELEASE, from_user_obj, None, actor, reason_code,
             "manual", note or (f"离职批量释放（原因 {reason_code}）"
                                + (f"；解除 {cleared} 名协办" if cleared else "")),
             old_dept_id, None)
        released += 1
    if released:
        write_log("离职批量释放", "客户", from_user.real_name,
                  f"释放 {released} 家客户到公共池（原因 {reason_code}）",
                  operator=user_name(_actor_id(actor)))
    # 即使一家没释放也要提交：SELECT ... FOR UPDATE 已开启事务并持有行锁。
    db.session.commit()
    return released


def batch_transfer(from_user, to_user, actor=None, reason="离职批量移交",
                   customer_ids=None, note=""):
    """批量移交某人名下全部私有客户（离职一键移交）。

    过滤口径按 ``pool_status``（旧 ``pool`` 不再是权威读源，清单 #5）。
    ``reason`` 的参数化（清单 #11）与逐条失败明细（#29）属 W6，本波不改语义。
    """
    actor = actor or current_user
    query = Customer.query.filter(
        Customer.owner_id == from_user.id,
        Customer.pool_status == pool_rules.PRIVATE,
        Customer.is_deleted.is_(False),
    )
    if customer_ids:
        query = query.filter(Customer.id.in_(customer_ids))
    customers = query.with_for_update().all()
    moved = 0
    for customer in customers:
        from_user_obj = customer.owner
        old_dept_id = customer.dept_id
        customer.owner_id = to_user.id
        customer.owner_name = to_user.real_name
        # R3-3 同口径（与单条 transfer 一致）：归属部门无条件取接收人部门
        customer.dept_id = to_user.dept_id
        customer.release_reason = None
        _log(customer, ACTION_TRANSFER, from_user_obj, to_user, actor, reason,
             "manual", note or "离职批量移交", old_dept_id, customer.dept_id)
        moved += 1
    if moved:
        write_log("离职批量移交", "客户", from_user.real_name,
                  f"移交 {moved} 家客户给 {to_user.real_name}",
                  operator=user_name(_actor_id(actor)))
    # 同 batch_release：SELECT ... FOR UPDATE 已持有行锁，零变更也要提交。
    db.session.commit()
    return moved
