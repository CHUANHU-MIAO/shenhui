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
from math import ceil

from dataclasses import dataclass, field

from flask_login import current_user
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from config import DEPT_MANAGER
from domain import customer_pool as pool_rules
from extensions import db
from models import (Customer, CustomerClaim, CustomerCoOwner, CustomerTransfer,
                     CustomerTransferRequest, Role, User, get_setting,
                     sync_customer_segment)
from services import notification_service
from utils import data_scope as scope_guard
from utils.audit import write_log
from utils.people import user_name

# 流转动作常量（写入 customer_transfers.action，禁止散落字面量）
ACTION_TRANSFER = "transfer"
ACTION_RELEASE = "release"
ACTION_CLAIM = "claim"
ACTION_CLAIM_REJECT = "claim_reject"
ACTION_LOCK = "lock"
ACTION_UNLOCK = "unlock"

# 直接移交成功时作废同客户 pending 移交申请的裁决说明（写
# ``customer_transfer_requests.decision_note``，同时作为操作日志的取消原因）。
TRANSFER_REQUEST_CANCEL_NOTE = "已被直接移交取消"

# V1.3 R2-11 业务事件编码
EVENT_CLAIM_SUBMITTED = "claim.submitted"
EVENT_CLAIM_APPROVED = "claim.approved"
EVENT_CLAIM_REJECTED = "claim.rejected"
EVENT_CUSTOMER_RELEASED = "customer.released"
EVENT_CUSTOMER_LOCKED = "customer.locked"
EVENT_CUSTOMER_UNLOCKED = "customer.unlocked"

# R2-5 认领冷却期：系统设置键 + 基线默认值（AGENTS §2.7 配置优先，禁止硬编码在页面）。
CLAIM_COOLDOWN_SETTING = "crm_claim_cooldown_days"
CLAIM_COOLDOWN_DEFAULT_DAYS = 7

# R2-10 释放后冷却期：原主负责人自释放起不可认领同一客户。
CLAIM_RELEASE_COOLDOWN_SETTING = "crm_claim_release_cooldown_days"
CLAIM_RELEASE_COOLDOWN_DEFAULT_DAYS = 30

# 认领审批 SLA：系统设置键 + 基线默认值（V1.3 §5.5；默认 48 小时，必须是正整数）。
# 超过 SLA 的 pending 认领单：审批页标红，经理可「退回超时申请」；
# 也可由 jobs/claim_timeout_job.py 批量标记为 expired（见 expire_overdue_claims）。
CLAIM_SLA_SETTING = "crm_claim_sla_hours"
CLAIM_SLA_DEFAULT_HOURS = 48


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


def claim_release_cooldown_days() -> int:
    """R2-10 释放后冷却天数（``crm_claim_release_cooldown_days``）。

    默认 30 天；``0`` 表示不设冷却；非法值回退默认值。
    """
    raw = get_setting(
        CLAIM_RELEASE_COOLDOWN_SETTING,
        str(CLAIM_RELEASE_COOLDOWN_DEFAULT_DAYS),
    )
    try:
        days = int(str(raw).strip())
    except (TypeError, ValueError):
        return CLAIM_RELEASE_COOLDOWN_DEFAULT_DAYS
    return days if days >= 0 else CLAIM_RELEASE_COOLDOWN_DEFAULT_DAYS


def claim_sla_hours() -> int:
    """认领审批 SLA 小时数（系统设置 ``crm_claim_sla_hours``，默认 48）。

    只接受正整数；留空、0、负数、非数字一律回退默认值（fail-safe 偏保守）。
    """
    raw = get_setting(CLAIM_SLA_SETTING, str(CLAIM_SLA_DEFAULT_HOURS))
    try:
        hours = int(str(raw).strip())
    except (TypeError, ValueError):
        return CLAIM_SLA_DEFAULT_HOURS
    return hours if hours > 0 else CLAIM_SLA_DEFAULT_HOURS


def claim_sla_state(claim_row, now=None) -> dict:
    """计算单个认领单的 SLA 状态，供审批页标红与退回校验共用。

    返回 ``{sla_hours, age_hours, overdue, overdue_hours}``：
    * ``overdue`` 只对 ``pending`` 生效（已处理单一律不算超时）；
    * ``overdue_hours`` 取超时小时数向下取整且至少 1，用于页面展示「已超时 X 小时」。
    """
    now = now or datetime.now()
    submitted = getattr(claim_row, "submitted_at", None)
    age_hours = 0.0
    if submitted is not None:
        age_hours = max(0.0, (now - submitted).total_seconds() / 3600.0)
    sla_hours = claim_sla_hours()
    overdue = (
        getattr(claim_row, "status", None) == "pending"
        and age_hours > sla_hours
    )
    return {
        "sla_hours": sla_hours,
        "age_hours": age_hours,
        "overdue": overdue,
        "overdue_hours": max(1, int(age_hours - sla_hours)) if overdue else 0,
    }


class TransferError(Exception):
    """流转用例失败：调用方转成 flash / 400，不暴露内部异常。"""


@dataclass
class BatchItemResult:
    """批量交接的单条结果（R6-3/R6-4：成功/失败逐条可读）。"""

    customer_id: int | None
    customer_no: str | None
    customer_name: str | None
    action: str
    ok: bool
    reason: str = ""
    to_user_id: int | None = None
    to_user_name: str | None = None


@dataclass
class BatchOutcome:
    """批量交接的汇总：``items`` 逐条 + 计数 + 失败单列。"""

    to_user: object = None
    items: list = field(default_factory=list)

    @property
    def ok_count(self) -> int:
        return sum(1 for it in self.items if it.ok)

    @property
    def fail_count(self) -> int:
        return sum(1 for it in self.items if not it.ok)

    @property
    def failures(self) -> list:
        return [it for it in self.items if not it.ok]

    def add(self, customer, *, ok, action, reason="", to_user=None):
        target = to_user or self.to_user
        self.items.append(BatchItemResult(
            customer_id=getattr(customer, "id", None),
            customer_no=getattr(customer, "customer_no", None),
            customer_name=getattr(customer, "name", None),
            action=action, ok=ok, reason=reason,
            to_user_id=getattr(target, "id", None),
            to_user_name=getattr(target, "real_name", None),
        ))

    def add_by_id(self, customer_id, *, ok, action, reason="", to_user=None):
        """单条失败时客户对象可能已脱管，退化为按 ID 记录（名字尽量补）。"""
        target = to_user or self.to_user
        row = db.session.get(Customer, customer_id)
        self.items.append(BatchItemResult(
            customer_id=customer_id,
            customer_no=getattr(row, "customer_no", None) if row else None,
            customer_name=getattr(row, "name", None) if row else None,
            action=action, ok=ok, reason=reason,
            to_user_id=getattr(target, "id", None),
            to_user_name=getattr(target, "real_name", None),
        ))


def _actor_id(actor=None):
    actor = actor or current_user
    return getattr(actor, "id", None)


def _dept_manager(dept_id):
    """返回指定部门的在岗部门经理；无部门或未配置时返回 None。"""
    if not dept_id:
        return None
    return (
        User.query
        .join(Role, User.role_id == Role.id)
        .filter(
            User.dept_id == dept_id,
            User.status == "启用",
            Role.name == DEPT_MANAGER,
        )
        .first()
    )


def _notify_customer(customer, users, event, title, body):
    """登记客户业务事件的站内待办和邮件副本；由调用方业务事务统一提交。"""
    return notification_service.emit(
        event,
        "customer",
        customer.customer_no,
        users,
        title,
        body,
        f"/customers/{customer.id}",
    )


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


def _clear_claim_mirror(customer, claim_id):
    """清除客户 ``claim_status`` 待审批镜像（仅当没有其它 pending 认领单时）。

    ``claim_status`` 只是「当前有无待审批认领」的镜像，权威状态在
    ``customer_claims.status``；撤回/退回/超时失效都必须同步清掉镜像，否则
    客户会一直显示「已有同事申请中」且服务端 ``claim`` 也会拒绝新申请。
    """
    if customer is None:
        return
    other_pending = (
        db.session.query(CustomerClaim.id)
        .filter(
            CustomerClaim.customer_id == customer.id,
            CustomerClaim.id != claim_id,
            CustomerClaim.status == "pending",
        )
        .first()
    )
    if other_pending is None:
        customer.claim_status = pool_rules.CLAIM_STATUS_NONE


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


def validate_receiver_for_customer(customer, to_user):
    """R6-3：逐条校验接收人是否可接管该客户。返回 ``None`` 表示通过，否则返回原因。

    校验两条硬要求：
    1. **在职**：接收人必须是「启用」账号（冻结/停用一律不可作为接收人，否则会把
       客户交给一个登不进系统的人）；
    2. **数据范围**：接收人必须能覆盖到这条客户。口径与移交一致——超管与总经理不受
       部门限制；部门经理限本部门；员工只能接收「其本人部门」的客户（员工不能跨部门
       接管他人客户）。部门按**客户当前归属部门**判定（客户归属部门即业务归属部门）。
    """
    if to_user is None or getattr(to_user, "id", None) is None:
        return "接收人无效"
    if not getattr(to_user, "can_login", True):
        return f"接收人 {to_user.real_name or to_user.username} 账号非启用状态（冻结/停用），不可接收"
    from domain.context import GM, MANAGER, SUPER, role_of

    role = role_of(to_user)
    if role in (SUPER, GM):
        return None  # 超管/总经理不受部门限制
    target_dept = getattr(to_user, "dept_id", None)
    if target_dept is None:
        return None  # 无部门接收人：归属部门随之为空，最小可见，不阻断
    if role == MANAGER:
        # 部门经理限本部门：客户的归属部门必须与他同部门
        cust_dept = getattr(customer, "dept_id", None)
        if cust_dept is not None and cust_dept != target_dept:
            return (f"接收人 {to_user.real_name} 是部门经理，只能接收本部门客户"
                    f"（该客户归属部门不同）")
        return None
    # 员工：只能接收本部门的客户（数据范围=本人主负责/协办，跨部门接收会看不到）
    cust_dept = getattr(customer, "dept_id", None)
    if cust_dept is not None and cust_dept != target_dept:
        return (f"接收人 {to_user.real_name} 的数据范围不含该客户"
                f"（客户归属部门与接收人部门不一致）")
    return None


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


def _latest_release(customer_id):
    """该客户最近一次释放流水；冷却判定以其中的原负责人为准。"""
    return (
        db.session.query(CustomerTransfer)
        .filter(
            CustomerTransfer.customer_id == customer_id,
            CustomerTransfer.action == ACTION_RELEASE,
        )
        .order_by(
            CustomerTransfer.created_at.desc().nullslast(),
            CustomerTransfer.id.desc(),
        )
        .first()
    )


def _cancel_pending_transfer_requests(customer, actor, replaced_from=None):
    """作废该客户当前 pending 的移交申请（直接移交成功后、同一事务内调用）。

    ``customer_transfer_requests`` 的 ``ux_customer_transfer_requests_pending``
    只约束 pending 行，所以直接移交（经理直移 / 回收改派等）改完主负责人后，
    旧申请必须立即收口：否则审批列表会留下一条 ``from_user_id`` 已不再是
    负责人的“幽灵申请”，经理点通过只会拿到失败提示。

    行锁顺序与 ``customer_transfer_request_service.decide`` 一致（先客户行、
    后申请行），调用方 :func:`transfer` 已持有客户行锁，本函数只加申请行锁。
    返回被取消的条数；不提交事务——由 :func:`transfer` 的主事务一并提交。
    """
    rows = (
        db.session.query(CustomerTransferRequest)
        .filter(
            CustomerTransferRequest.customer_id == customer.id,
            CustomerTransferRequest.status == "pending",
        )
        .with_for_update()
        .all()
    )
    if not rows:
        return 0
    now = datetime.now()
    operator = user_name(_actor_id(actor))
    for row in rows:
        row.status = "cancelled"
        row.decision_note = TRANSFER_REQUEST_CANCEL_NOTE
        row.decided_by_id = _actor_id(actor)
        row.decided_at = now
        row.updated_at = now
        write_log(
            "取消移交申请",
            "客户",
            customer.customer_no,
            f"移交申请 #{row.id} 已取消：{TRANSFER_REQUEST_CANCEL_NOTE}"
            + (f"（原负责人 {replaced_from}，现负责人 {customer.owner_name}）"
               if replaced_from else ""),
            operator=operator,
        )
    return len(rows)


def transfer(customer, to_user, actor=None, reason="", note="", source="manual",
             clear_coowners=False):
    """独占转移：owner_id 从原持有人改为 to_user，原持有人立即失去权限。

    R3-6：移交**必须**选择原因并填写备注；原因取
    ``domain.customer_pool.TRANSFER_REASONS`` 编码（V1.3 未给出编码表，
    本波按交接归因收敛，待 Lead 确认）。
    R3-4：``clear_coowners=True`` 时同时解除协办关系，默认保留。

    互斥：直接移交成功后，同客户所有 pending 的「员工移交申请」在同一事务内
    置 ``cancelled`` 并留操作日志——主负责人已由本次移交决定，旧申请不得
    再被批准，也不允许继续挂在审批列表里。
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
    # C1 / 施工单 0010：板块与归属部门同源、同事务——dept_id 变了，同一行的
    # segment 立刻跟随新部门，避免「部门是国内、客户算国外」的口径漂移。
    sync_customer_segment(customer)
    # 私有客户不再挂释放原因（§5.6 三字段共同表达池内状态）
    customer.release_reason = None
    cleared = _clear_coowners(customer, actor) if clear_coowners else 0
    _log(customer, ACTION_TRANSFER, from_user, to_user, actor, reason_code, source,
         note_text, old_dept_id, customer.dept_id)
    # 互斥（同一事务）：主负责人已改，pending 的员工移交申请一律作废并留日志。
    cancelled_requests = _cancel_pending_transfer_requests(
        customer, actor, replaced_from=old_name)
    write_log("客户移交", "客户", customer.customer_no,
              f"{old_name or '—'} → {to_user.real_name}"
              + (f"（同时解除 {cleared} 名协办）" if cleared else "")
              + (f"（同时取消 {cancelled_requests} 条待审批移交申请）"
                 if cancelled_requests else ""),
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
    # 先读取 owner（会触发 lazy load），再清 dept，最后切 pool_status：
    # 0015 的 CHECK 要求非私有客户不得有 dept_id，顺序反了会在 autoflush 时
    # 写入 "public + 原部门" 被约束拒绝。
    from_user = customer.owner
    old_dept_id = customer.dept_id
    customer.owner_id = None
    customer.owner_name = None
    # D66：释放即回到「无归属」——归属部门一起清，否则会出现「无主负责人却有归属部门」，
    # 且原部门经理仍能按 dept_id 匹配到该客户（与 §5.1「公共池仅开放名称与地区」相悖）。
    # 原部门已在下面写进 customer_transfers.from_dept_id，审计不丢。
    # C1 / 施工单 0010：**segment 不清**——公共池客户仍要分国内/国外，它不是归属部门
    # 的镜像，而是「这条客户属于哪个板块」的持久属性（同 §一「释放 / 锁定」一行）。
    customer.dept_id = None
    _set_status(customer, pool_rules.PUBLIC)
    customer.claim_status = pool_rules.CLAIM_STATUS_NONE
    customer.release_reason = reason_code
    customer.released_at = datetime.now()
    cleared = _clear_coowners(customer, actor)
    old_manager = _dept_manager(old_dept_id)
    _log(customer, ACTION_RELEASE, from_user, None, actor, reason_code, source,
         note or (f"释放原因：{pool_rules.release_reason_label(reason_code)}"
                  + (f"；解除 {cleared} 名协办" if cleared else "")),
         old_dept_id, None)
    write_log("客户释放", "客户", customer.customer_no,
              f"释放到公共客户池（原因 {reason_code}"
              f"{'，解除 %d 名协办' % cleared if cleared else ''}）",
              operator=user_name(_actor_id(actor)))
    _notify_customer(
        customer, [from_user, old_manager], EVENT_CUSTOMER_RELEASED,
        "客户已释放至公共池", "客户主负责人归属已解除，请关注后续流转。",
    )
    db.session.commit()
    return customer


def lock(customer, actor=None, reason=""):
    """总经理锁定公共客户：从公共池列表消失，员工完全看不到。

    池状态走 ``pool_status='locked'``（D5）；``claim_status`` 不再承载锁定。

    **锁定原因在服务层强制**：必须是 ``domain.customer_pool.LOCK_REASONS`` 的
    字典编码且不能为空。路由层的表单校验只影响页面观感，脚本/服务直接调用同样
    会被拒绝（AGENTS §2.3：权限与关键必填必须服务端强制）。
    """
    actor = actor or current_user
    reason_code = pool_rules.normalize_optional_reason(
        reason, pool_rules.LOCK_REASONS
    )
    if reason_code is None:
        raise TransferError(
            f"锁定原因「{reason}」不在字典范围（{', '.join(pool_rules.LOCK_REASONS)}）"
        )
    if not reason_code:
        raise TransferError("锁定必须选择原因（锁定原因字典编码），未做任何变更")
    customer = _locked_customer(customer.id)
    if customer is None:
        return _fail("客户不存在")
    # D66：锁定只能来自公共池（状态机里 private → locked 非法），锁定态同样「无归属」。
    # 正常路径上公共池客户的 dept_id 已为空，这里清的是 0007 之前的历史残留，
    # 否则「锁定客户带部门」会与 release/unlock 的同口径自相矛盾。
    # C1 / 施工单 0010：segment 保持——锁定区同样要能按国内/国外区分。
    customer.dept_id = None
    _set_status(customer, pool_rules.LOCKED)
    creator = customer.creator or (
        db.session.get(User, customer.created_by_id)
        if customer.created_by_id else None
    )
    _log(customer, ACTION_LOCK, customer.owner, None, actor, reason_code)
    write_log("锁定公共客户", "客户", customer.customer_no,
              reason_code or pool_rules.POOL_STATUS_LABELS[pool_rules.LOCKED],
              operator=user_name(_actor_id(actor)))
    if creator is not None and creator.id != _actor_id(actor):
        _notify_customer(
            customer, creator, EVENT_CUSTOMER_LOCKED,
            "客户已锁定", "该客户当前处于锁定状态。",
        )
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
    # D66：解锁回到公共池 = 仍无归属，归属部门一起清。锁定客户在状态机里只能来自
    # 公共池（private → locked 非法），正常路径上 dept_id 本就为空；这里清的是
    # 0007 之前的历史残留，避免「解锁后又出现 public + 有部门」。
    # 必须先清 dept 再切 PUBLIC：0015 的 CHECK 不允许 public 带 dept_id。
    customer.dept_id = None
    _set_status(customer, pool_rules.PUBLIC)
    _log(customer, ACTION_UNLOCK, None, None, actor, reason_code)
    write_log("解锁公共客户", "客户", customer.customer_no,
              reason_code or "解除锁定", operator=user_name(_actor_id(actor)))
    db.session.commit()
    return customer


def claim(customer, claimant, actor=None, reason="", followup_plan=""):
    """员工认领公共客户：生成待审批认领单，客户仍是公共池（认领态待审批）。

    R2-2：同一客户同一时间只允许一个有效认领申请——服务层先查 pending 并给出
    「已有同事申请中」，数据库部分唯一索引兜底并发窗口。
    """
    actor = actor or current_user
    reason_text = (reason or "").strip()
    plan_text = (followup_plan or "").strip()
    if len(reason_text) < 5:
        raise TransferError("认领理由必填，且不少于 5 个字符")
    if len(plan_text) < 5:
        raise TransferError("预计跟进计划必填，且不少于 5 个字符")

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

    # R2-10：原主负责人释放后默认 30 天内不可认领同一客户；历史释放时间
    # 保持 NULL，不做猜测性回填，因此历史池客户不受追溯性冷却影响。
    release_cooldown = claim_release_cooldown_days()
    if release_cooldown and customer.released_at is not None:
        latest_release = _latest_release(customer.id)
        if (
            latest_release is not None
            and latest_release.from_user_id == claimant.id
        ):
            now = datetime.now()
            deadline = customer.released_at + timedelta(days=release_cooldown)
            if deadline > now:
                remaining = max(
                    1, ceil((deadline - now).total_seconds() / 86400.0)
                )
                return _fail(
                    f"该客户释放后原主负责人冷却期内不可认领"
                    f"（剩余 {remaining} 天，可认领日期：{deadline:%Y-%m-%d}；"
                    f"冷却天数见系统设置 {CLAIM_RELEASE_COOLDOWN_SETTING}，"
                    f"当前 {release_cooldown}）"
                )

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
    dept_id = getattr(claimant, "dept_id", None)
    # 公共池客户正常无归属部门；若历史数据仍保留部门，则优先通知该客户原归属
    # 部门经理。否则通知申请人所在部门经理，与认领单审批人保持同一口径。
    approver = _dept_manager(customer.dept_id or dept_id)
    claim_row = CustomerClaim(
        customer_id=customer.id,
        claimant_id=claimant.id,
        claimant_name=claimant.real_name,
        approver_id=getattr(approver, "id", None),
        approver_name=approver.real_name if approver else None,
        status="pending",
        reason=reason_text,
        followup_plan=plan_text,
    )
    db.session.add(claim_row)
    _log(customer, ACTION_CLAIM, None, claimant, actor, "",
         "manual", "员工认领公共客户")
    write_log("认领公共客户", "客户", customer.customer_no,
              f"{claimant.real_name} 认领，待审批",
              operator=user_name(_actor_id(actor)))
    if approver is not None:
        _notify_customer(
            customer, approver, EVENT_CLAIM_SUBMITTED,
            "客户认领申请待审批",
            f"{claimant.real_name} 提交了客户认领申请。",
        )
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
        # C1 / 施工单 0010：认领通过即形成归属，板块随认领人部门同事务写入。
        sync_customer_segment(customer)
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
    opinion_text = (opinion or "").strip()
    detail = msg
    if not approved and opinion_text:
        detail += f"；审批意见：{opinion_text}"
    write_log("审批认领", "客户", customer.customer_no, detail,
              operator=user_name(_actor_id(actor)))
    event = EVENT_CLAIM_APPROVED if approved else EVENT_CLAIM_REJECTED
    title = "客户认领已通过" if approved else "客户认领被驳回"
    body = ("认领审批已通过，客户已转为私有。" if approved
            else "认领申请被驳回，客户已退回公共池。")
    if not approved and opinion_text:
        title += f"：{opinion_text}"
        body += f" 审批意见：{opinion_text}"
    _notify_customer(customer, claimant, event, title, body)
    db.session.commit()
    return row


def withdraw_claim(claim_row, actor=None):
    """申请人撤回自己的待审批认领：``pending → cancelled``。

    只有申请人本人可以撤回（他人/经理/GM 都不能代撤回）；撤回后客户
    ``claim_status`` 回到空值，重新进入可认领状态。已处理单再次调用会被
    幂等拦截，不重复写日志。
    """
    actor = actor or current_user
    row = _locked_claim(claim_row.id)
    if row is None:
        return _fail("认领单不存在")
    if row.claimant_id != _actor_id(actor):
        raise TransferError("只能撤回本人的认领申请")
    if row.status != "pending":
        raise TransferError("该认领申请已处理，不能撤回")

    customer = _locked_customer(row.customer_id)
    _clear_claim_mirror(customer, row.id)
    row.status = "cancelled"
    row.opinion = "申请人撤回"
    row.approved_at = datetime.now()
    customer_no = (
        customer.customer_no if customer is not None else str(row.customer_id)
    )
    write_log(
        "撤回认领",
        "客户",
        customer_no,
        f"{row.claimant_name or user_name(_actor_id(actor))} 撤回待审批认领",
        operator=user_name(_actor_id(actor)),
    )
    db.session.commit()
    return row


def return_overdue_claim(claim_row, actor=None, reason=""):
    """经理退回**已超过 SLA** 的待审批认领：``pending → cancelled``。

    与「驳回」不同：退回不计入 R2-5 驳回冷却期，状态记为 ``cancelled``，
    仅用于处理长期无人审批的队列积压。原因必填；服务端再次校验确实已超时，
    防止绕过页面把正常申请退回。
    """
    actor = actor or current_user
    reason_text = (reason or "").strip()
    if not reason_text:
        raise TransferError("退回超时申请必须填写原因")

    row = _locked_claim(claim_row.id)
    if row is None:
        return _fail("认领单不存在")
    if row.status != "pending":
        raise TransferError("该认领申请已处理，不能退回")
    state = claim_sla_state(row)
    if not state["overdue"]:
        raise TransferError(
            f"该认领申请未超过 SLA（{state['sla_hours']} 小时），无需退回"
        )

    customer = _locked_customer(row.customer_id)
    _clear_claim_mirror(customer, row.id)
    row.status = "cancelled"
    row.opinion = f"退回超时申请：{reason_text}"
    row.approver_id = row.approver_id or _actor_id(actor)
    row.approver_name = row.approver_name or user_name(_actor_id(actor))
    row.approved_at = datetime.now()
    customer_no = (
        customer.customer_no if customer is not None else str(row.customer_id)
    )
    write_log(
        "退回超时认领",
        "客户",
        customer_no,
        f"认领单 #{row.id} 超过 SLA {state['sla_hours']} 小时，"
        f"已超时 {state['overdue_hours']} 小时；退回原因：{reason_text}",
        operator=user_name(_actor_id(actor)),
    )
    db.session.commit()
    return row


def expire_overdue_claims(now=None):
    """批量把超过 SLA 的 pending 认领标记为 ``expired``（超时任务入口）。

    状态选择 ``expired`` 而不是 ``cancelled``：让「系统自动超时失效」与
    「申请人主动撤回 / 经理手工退回」在审计上可区分；两者都不计入驳回冷却期。
    客户 ``claim_status`` 同步清空，重新进入可认领状态。

    幂等：只处理 ``status='pending'`` 且 ``submitted_at < now - SLA`` 的单，
    重复执行不会重复处理同一单。返回统计字典，供计划任务/手工执行打印。
    """
    now = now or datetime.now()
    sla_hours = claim_sla_hours()
    cutoff = now - timedelta(hours=sla_hours)
    candidates = (
        db.session.query(CustomerClaim)
        .filter(
            CustomerClaim.status == "pending",
            CustomerClaim.submitted_at.isnot(None),
            CustomerClaim.submitted_at < cutoff,
        )
        .order_by(CustomerClaim.id)
        .all()
    )
    expired = 0
    for candidate in candidates:
        row = _locked_claim(candidate.id)
        if row is None or row.status != "pending":
            continue
        if row.submitted_at is None or row.submitted_at >= cutoff:
            continue
        customer = _locked_customer(row.customer_id)
        _clear_claim_mirror(customer, row.id)
        row.status = "expired"
        row.opinion = f"审批超时（SLA {sla_hours} 小时）自动失效"
        row.approved_at = now
        customer_no = (
            customer.customer_no if customer is not None else str(row.customer_id)
        )
        write_log(
            "认领超时失效",
            "客户",
            customer_no,
            f"认领单 #{row.id} 超过 SLA {sla_hours} 小时未审批，自动标记 expired",
            operator="系统",
        )
        expired += 1
    db.session.commit()
    return {
        "sla_hours": sla_hours,
        "cutoff": cutoff,
        "scanned": len(candidates),
        "expired": expired,
    }


def batch_release(from_user, actor=None, reason="", note="", customer_ids=None):
    """批量释放某人名下全部私有客户到公共池（离职一键释放）。

    R2-8：原因必填且必须是表 5-4 编码（#10：去掉旧的硬编码「离职批量释放」）。
    返回释放条数（兼容旧调用方）；需要逐条明细时用
    :func:`batch_release_detailed`（R6-4：统一释放原因、逐条记录与逐条结果）。
    """
    return batch_release_detailed(
        from_user, actor=actor, reason=reason, note=note,
        customer_ids=customer_ids).ok_count


def batch_transfer(from_user, to_user, actor=None, reason="离职批量移交",
                   customer_ids=None, note=""):
    """批量移交某人名下全部私有客户（离职一键移交）。

    过滤口径按 ``pool_status``（旧 ``pool`` 不再是权威读源，清单 #5）。
    返回移交条数（兼容旧调用方）；需要逐条明细与"失败条目单列原因"时用
    :func:`batch_transfer_detailed`（R6-3）。
    """
    return batch_transfer_detailed(
        from_user, to_user, actor=actor, reason=reason,
        customer_ids=customer_ids, note=note).ok_count


def _owned_private_customer_ids(from_user, customer_ids=None):
    """该员工名下、私有、未软删的客户 ID（批次内快照的依据）。"""
    query = Customer.query.filter(
        Customer.owner_id == from_user.id,
        Customer.pool_status == pool_rules.PRIVATE,
        Customer.is_deleted.is_(False),
    )
    if customer_ids:
        query = query.filter(Customer.id.in_(list(customer_ids)))
    return [row[0] for row in query.with_entities(Customer.id).all()]


def _batch_customers_for_scope(from_user, customer_ids, actor):
    """解析整批客户并在任何业务校验/写库前做统一范围预检。

    ``customer_ids is None``（或空集合，兼容旧调用方）时先解析该员工名下全部
    私有客户，再对解析结果整体校验；显式 ID 则保留原请求顺序，不先按
    owner/pool_status 静默过滤，否则越权条目会在进入校验前消失。
    """
    requested = []
    if customer_ids is not None:
        seen = set()
        for raw in customer_ids:
            try:
                cid = int(str(raw).strip())
            except (TypeError, ValueError):
                cid = raw
            if cid in seen:
                continue
            seen.add(cid)
            requested.append(cid)

    if not requested:
        customers = (
            Customer.query
            .filter(
                Customer.owner_id == from_user.id,
                Customer.pool_status == pool_rules.PRIVATE,
                Customer.is_deleted.is_(False),
            )
            .order_by(Customer.id)
            .all()
        )
    else:
        numeric_ids = [cid for cid in requested if isinstance(cid, int)]
        rows = (
            Customer.query.filter(Customer.id.in_(numeric_ids)).all()
            if numeric_ids else []
        )
        by_id = {row.id: row for row in rows}
        customers = [by_id.get(cid, cid) for cid in requested]

    return scope_guard.assert_all_in_scope(customers, actor)


def batch_release_detailed(from_user, actor=None, reason="", note="",
                           customer_ids=None):
    """R6-4：批量释放，**逐条记录、逐条结果**，单条失败不整批回滚。

    统一释放原因（表 5-4 字典编码，原因非法则整批拒绝，不做任何变更）；逐条用
    savepoint 包住，某条失败只回滚该条并在结果里单列原因，已成功的条目照常落库。
    """
    actor = actor or current_user
    customers = _batch_customers_for_scope(from_user, customer_ids, actor)
    try:
        reason_code = pool_rules.require_release_reason(reason)
    except pool_rules.PoolRuleError as exc:
        raise TransferError(str(exc)) from None

    outcome = BatchOutcome()
    for requested in customers:
        cid = requested.id
        try:
            with db.session.begin_nested():
                customer = _locked_customer(cid)
                if customer is None:
                    raise TransferError("客户不存在")
                if customer.is_deleted:
                    raise TransferError("客户已逻辑删除，不可释放")
                if customer.owner_id != from_user.id:
                    raise TransferError("客户不属于待交接员工，不可释放")
                if customer.pool_status != pool_rules.PRIVATE:
                    raise TransferError("客户已不在私有状态，不可释放")
                from_user_obj = customer.owner or from_user
                old_dept_id = customer.dept_id
                old_manager = _dept_manager(old_dept_id)
                customer.owner_id = None
                customer.owner_name = None
                # D66：与单条 release 同口径——释放即无归属，部门一并清；
                # segment 保留（C1 / 施工单 0010：释放只清 dept_id）。
                customer.dept_id = None
                customer.claim_status = pool_rules.CLAIM_STATUS_NONE
                customer.release_reason = reason_code
                customer.released_at = datetime.now()
                customer.pool_status = pool_rules.PUBLIC
                cleared = _clear_coowners(customer, actor)
                _log(customer, ACTION_RELEASE, from_user_obj, None, actor, reason_code,
                     "manual", note or (f"离职批量释放（原因 {reason_code}）"
                                        + (f"；解除 {cleared} 名协办" if cleared else "")),
                     old_dept_id, None)
                _notify_customer(
                    customer, [from_user_obj, old_manager], EVENT_CUSTOMER_RELEASED,
                    "客户已批量释放至公共池",
                    "客户主负责人归属已解除，请关注后续流转。",
                )
            outcome.add(customer, ok=True, action=ACTION_RELEASE)
        except Exception as exc:  # noqa: BLE001 —— 单条失败不阻断整批（R6-4）
            outcome.add_by_id(cid, ok=False, action=ACTION_RELEASE,
                              reason=f"{type(exc).__name__}: {exc}")
        db.session.commit()  # 逐条落库：成功条目立即可见，不被后续失败牵连

    if outcome.ok_count:
        write_log("离职批量释放", "客户", from_user.real_name,
                  f"释放 {outcome.ok_count} 家客户到公共池（原因 {reason_code}）",
                  operator=user_name(_actor_id(actor)))
        db.session.commit()
    return outcome


def batch_transfer_detailed(from_user, to_user, actor=None, reason="离职批量移交",
                            customer_ids=None, note=""):
    """R6-3：批量移交，**逐条校验接收人在职与数据范围，失败条目单列原因**。

    单条用 savepoint 包住：接收人不在职 / 数据范围不覆盖该客户 → 该条失败（原因
    写进结果），其余条目照常落库；不整批单事务回滚。
    """
    actor = actor or current_user
    customers = _batch_customers_for_scope(from_user, customer_ids, actor)
    outcome = BatchOutcome(to_user=to_user)
    for requested in customers:
        cid = requested.id
        try:
            with db.session.begin_nested():
                customer = _locked_customer(cid)
                if customer is None:
                    raise TransferError("客户不存在")
                if customer.is_deleted:
                    raise TransferError("客户已逻辑删除，不可移交")
                if customer.owner_id != from_user.id:
                    raise TransferError("客户不属于待交接员工，不可移交")
                if customer.pool_status != pool_rules.PRIVATE:
                    raise TransferError("客户已不在私有状态，不可移交")
                reason_text = validate_receiver_for_customer(customer, to_user)
                if reason_text:
                    raise TransferError(reason_text)
                from_user_obj = customer.owner
                old_dept_id = customer.dept_id
                customer.owner_id = to_user.id
                customer.owner_name = to_user.real_name
                # R3-3 同口径：归属部门无条件取接收人部门；板块同事务跟随
                # （C1 / 施工单 0010）。
                customer.dept_id = to_user.dept_id
                sync_customer_segment(customer)
                customer.release_reason = None
                _log(customer, ACTION_TRANSFER, from_user_obj, to_user, actor, reason,
                     "manual", note or "离职批量移交", old_dept_id, customer.dept_id)
            outcome.add(customer, ok=True, action=ACTION_TRANSFER)
        except Exception as exc:  # noqa: BLE001 —— 单条失败不阻断整批（R6-3）
            outcome.add_by_id(cid, ok=False, action=ACTION_TRANSFER,
                              reason=f"{type(exc).__name__}: {exc}")
        db.session.commit()

    if outcome.ok_count:
        write_log("离职批量移交", "客户", from_user.real_name,
                  f"移交 {outcome.ok_count} 家客户给 {to_user.real_name}"
                  + (f"，失败 {outcome.fail_count} 条" if outcome.fail_count else ""),
                  operator=user_name(_actor_id(actor)))
        db.session.commit()
    return outcome
