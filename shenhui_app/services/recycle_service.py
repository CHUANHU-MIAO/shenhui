"""回收候选生成与二次复核服务（V1.3 §5.4 / §5.6、表 4-3、表 5-3、表 5-4）。

需求口径（原文逐字）
--------------------
* **表 5-3 三类回流情形**：阶段为**线索或意向**、距最后一次进展达到期限仍无成交
  → 进入回收候选清单，向**部门经理**生成待办；阶段为**成交**、距最近一次成交
  超过复购周期 → 要求选择未继续成交原因，同时进入回收候选。人工决定是
  「**二次复核三选一：释放回池 / 延长跟进 / 改派他人**」。
* **§5.4 复核环节的约束**：「**回收候选不等于释放，系统只做提示与待办，任何释放
  都必须有人工动作**；复核结论需记录**复核人、结论、理由与新期限或接收人**；
  延长跟进最长 180 天且**只可续一次**，避免无限延期。」
* **§5.6 实现方式**：「回收候选由**定时任务按阶段期限批量算出**并写入候选表，
  复核动作在候选表上闭环，**客户状态只在复核结论确认后才变更**。」
* **权限表 line 384**：「回收候选复核 —— 销售员工**禁止** / 部门经理**本部门** /
  总经理**允许**」。服务端强制（AGENTS §2.3）。
* **R2-11**：复核结论生成**站内待办**（邮件通道留 W6）。

幂等策略（重复跑定时任务不产生重复候选）
--------------------------------------
一个客户在被「关闭」之前只保留 **1 条**未决候选：

* ``pending``（待复核）→ 未决；
* ``extended``（延长跟进）且 ``new_deadline`` 未到期 → 未决（延期期内不再打扰）；
* ``released`` / ``reassigned`` / 已到期的 ``extended`` → 已决，可再次生成。

生成只做 ``INSERT customer_recycle_candidates``（＋站内待办＋操作日志），
**绝不触碰 ``customers.pool_status`` / ``owner_id`` / ``dept_id``** —— 这是
「候选≠释放」的硬要求（§5.4）。

分层与事务
----------
* 权限在本层强制：:class:`RecyclePermissionError` 由路由转 403。
* 复核的释放支路**复用** ``customer_transfer_service.release``（表 5-4 字典编码、
  归属流水、操作日志），改派支路复用 ``customer_transfer_service.transfer``，
  **不另写一份释放/移交逻辑**。
* 候选行的结论字段在调用上述服务**之前**写入同一 session，随对方的 ``commit``
  一并落库，因此「客户状态变更」与「候选闭环」在同一事务内完成；对方失败
  回滚时候选也回滚，不会出现"候选已闭环但客户没动"的中间态。
* 候选表**没有**「理由/接收人」列（``models.py`` 本波禁改）：复核理由与接收人
  落 ``op_logs`` 与 ``customer_transfers``（接收人本就在归属流水里），
  候选行承担复核人/结论/时间/新期限。加列需先报方案（AGENTS §7.3）。
"""
from datetime import datetime, timedelta

from flask_login import current_user
from sqlalchemy import false

from config import (DEPT_MANAGER, crm_followup_recent_days,
                    crm_recycle_extend_max_days, crm_stage_deadline_days,
                    crm_stale_days)
from domain import customer as rules
from domain import customer_pool as pool_rules
from domain.context import GM, MANAGER, SUPER
from extensions import db
from models import (Customer, CustomerRecycleCandidate, NotificationLog, Role,
                    User)
from utils import data_scope as scope_guard
from utils.audit import write_log
from utils.context_factory import build_permission_context
from utils.people import user_name

# 站内待办登记（与 customer_coowner_service 同一约定：channel=inapp / status=pending；
# 邮件通道（email）由 W6 追加，这里只落站内待办，不伪造送达时间）。
CHANNEL_INAPP = "inapp"
STATUS_PENDING = "pending"
EVENT_CANDIDATE_CREATED = "recycle.candidate"
EVENT_REVIEW_DONE = "recycle.review"

# 改派默认移交原因（表 5-4 是释放原因，改派走 R3-6 的移交原因字典）
DEFAULT_REASSIGN_REASON = "WORKLOAD"


class RecycleError(Exception):
    """回收候选用例失败：路由转 flash / 400，不暴露内部异常。"""


class RecyclePermissionError(RecycleError):
    """权限不足：路由必须转 403（服务端强制，前端隐藏按钮不算数）。"""


def _actor_id(actor=None):
    actor = actor or current_user
    return getattr(actor, "id", None)


def _actor_name(actor=None):
    actor = actor or current_user
    return (getattr(actor, "real_name", None)
            or getattr(actor, "username", None) or "系统")


def _deny(message):
    db.session.rollback()
    raise RecyclePermissionError(message)


# ---------------------------------------------------------------------------
# 权限（V1.3 权限表 line 384）
# ---------------------------------------------------------------------------

def can_review_customer(customer, ctx=None, actor=None) -> bool:
    """能否复核该客户的回收候选：员工禁止 / 部门经理本部门 / 总经理与超管允许。

    2026-12-08 客户裁定：超管参与业务、拥有最高权限、不受部门限制，与
    ``can_release_or_lock`` 同口径放行（V1.3 §3.4 对系统管理员职责的限定已收口）。
    判定只看**当前** dept_id，不读缓存（客户移交后自动重算）。
    """
    if customer is None or getattr(customer, "is_deleted", False):
        return False
    ctx = ctx if ctx is not None else build_permission_context(actor or current_user)
    if ctx.role in (SUPER, GM):
        return True
    if ctx.role == MANAGER:
        dept = getattr(customer, "dept_id", None)
        return dept is not None and dept == ctx.dept_id
    return False


def can_review_list(ctx=None, user=None) -> bool:
    """能否进入回收候选列表页（员工一律禁止；超管按 2026-12-08 裁定放行）。"""
    ctx = ctx if ctx is not None else build_permission_context(user or current_user)
    return ctx.role in (SUPER, GM, MANAGER)


# ---------------------------------------------------------------------------
# 阶段期限（表 4-3，配置项由 config.crm_stage_deadline_days 提供）
# ---------------------------------------------------------------------------

def deadline_status(customer, today=None):
    """客户的阶段期限状态（剩余天数 / 是否超期），回收候选与看板共用同一口径。"""
    return rules.stage_deadline_status(
        customer.stage, crm_stage_deadline_days(customer.stage),
        last_followup_at=customer.last_followup_at,
        last_deal_date=customer.last_deal_date,
        created_at=customer.created_at,
        today=today,
    )


def deadline_candidates(today=None):
    """当前所有「阶段超期」的私有客户：``[(customer, status), ...]``。

    只看 ``pool_status='private'`` —— 公共池/已锁定客户不在归属人手上，
    不参与回收候选（§5.6：回收的是"私有客户回流"）。
    """
    rows = Customer.query.filter(
        Customer.is_deleted.is_(False),
        Customer.pool_status == pool_rules.PRIVATE,
        Customer.stage.in_(rules.DEADLINE_STAGES),
    ).all()
    result = []
    for customer in rows:
        status = deadline_status(customer, today=today)
        if status["overdue"]:
            result.append((customer, status))
    return result


# ---------------------------------------------------------------------------
# 生成回收候选（定时任务调用；幂等）
# ---------------------------------------------------------------------------

def _open_candidate_ids(customer_ids, now):
    """未决候选的客户 ID 集合（pending，或 extended 且新期限未到）。"""
    if not customer_ids:
        return set()
    rows = CustomerRecycleCandidate.query.filter(
        CustomerRecycleCandidate.customer_id.in_(list(customer_ids)),
    ).all()
    open_ids = set()
    for row in rows:
        if row.review_result == rules.REVIEW_PENDING:
            open_ids.add(row.customer_id)
        elif (row.review_result == rules.REVIEW_EXTENDED
              and row.new_deadline is not None and row.new_deadline > now):
            open_ids.add(row.customer_id)
    return open_ids


def _dept_manager(customer):
    """归属部门的在职部门经理（表 5-3：进入候选清单时向部门经理生成待办）。

    PK-08：不再读 ``User.is_dept_manager`` 布尔列（``domain/context.py`` 已声明
    该列仅作兼容/查询索引），改按**角色名**判定 —— 与 ``cli/db_init.py`` 把该
    布尔列按角色回写的口径同源，对现有数据行为等价；且与「谁能复核」的权威
    判定 :func:`can_review_customer`（角色 = 部门经理 且 同部门）同口径，
    收件人必然是有权处理该待办的人。
    """
    if not customer.dept_id:
        return None
    return (
        User.query
        .join(Role, User.role_id == Role.id)
        .filter(
            User.dept_id == customer.dept_id,
            User.status == "启用",
            Role.name == DEPT_MANAGER,
        )
        .first()
    )


def _notify(user, event, customer):
    """登记一条站内待办（notification_logs，channel=inapp / status=pending）。"""
    if user is None or getattr(user, "id", None) is None:
        return None
    row = NotificationLog(
        user_id=user.id,
        channel=CHANNEL_INAPP,
        event=event,
        object_type="customer",
        object_id=getattr(customer, "customer_no", None),
        status=STATUS_PENDING,
    )
    db.session.add(row)
    return row


def generate_candidates(today=None, commit=True):
    """按阶段期限批量算出回收候选并写候选表；重复跑不产生重复候选。

    返回统计字典 ``{scanned, overdue, created, skipped, candidate_ids}``。
    只写候选表 + 站内待办 + 操作日志，**不改任何客户字段**（§5.4 候选≠释放）。
    """
    now = datetime.now()
    pairs = deadline_candidates(today=today)
    open_ids = _open_candidate_ids([c.id for c, _ in pairs], now)
    scanned = Customer.query.filter(
        Customer.is_deleted.is_(False),
        Customer.pool_status == pool_rules.PRIVATE,
        Customer.stage.in_(rules.DEADLINE_STAGES),
    ).count()

    created, skipped = [], 0
    for customer, status in pairs:
        if customer.id in open_ids:
            skipped += 1
            continue
        row = CustomerRecycleCandidate(
            customer_id=customer.id,
            trigger_type=status["trigger_type"],
            due_at=status["deadline"],
            review_result=rules.REVIEW_PENDING,
        )
        db.session.add(row)
        db.session.flush()
        # 表 5-3：进入候选清单时向部门经理生成待办（复核动作在候选表上闭环）
        _notify(_dept_manager(customer), EVENT_CANDIDATE_CREATED, customer)
        write_log(
            "生成回收候选", "客户", customer.customer_no,
            f"{rules.RECYCLE_TRIGGER_LABELS.get(status['trigger_type'], '阶段超期')}"
            f"（阶段 {customer.stage}，期限 {status['deadline']:%Y-%m-%d}，"
            f"已超 {-status['remaining_days']} 天）",
            operator="系统",
        )
        created.append(row)
    if commit:
        db.session.commit()
    return {
        "scanned": scanned,
        "overdue": len(pairs),
        "created": len(created),
        "skipped": skipped,
        "candidate_ids": [row.id for row in created],
    }


# ---------------------------------------------------------------------------
# 复核（三选一：释放回池 / 延长跟进 / 改派他人）
# ---------------------------------------------------------------------------

def _locked_candidate(candidate_id):
    return (
        db.session.query(CustomerRecycleCandidate)
        .filter(CustomerRecycleCandidate.id == candidate_id)
        .with_for_update()
        .one_or_none()
    )


def _locked_customer(customer_id):
    return (
        db.session.query(Customer)
        .filter(Customer.id == customer_id)
        .with_for_update()
        .one_or_none()
    )


def _extended_times(customer_id, exclude_id=None):
    """该客户已用掉的「延长跟进」次数（§5.4：只可续一次）。"""
    query = CustomerRecycleCandidate.query.filter(
        CustomerRecycleCandidate.customer_id == customer_id,
        CustomerRecycleCandidate.review_result == rules.REVIEW_EXTENDED,
    )
    if exclude_id is not None:
        query = query.filter(CustomerRecycleCandidate.id != exclude_id)
    return query.count()


def parse_extend_days(raw, default=None):
    """延长天数：非法/越界抛 :class:`RecycleError`（上限可配置，默认 180）。"""
    maximum = crm_recycle_extend_max_days()
    if raw is None or str(raw).strip() == "":
        days = maximum if default is None else default
    else:
        try:
            days = int(str(raw).strip())
        except (TypeError, ValueError):
            raise RecycleError(f"延长天数必须是数字，收到 {raw!r}") from None
    if days <= 0 or days > maximum:
        raise RecycleError(
            f"延长天数必须在 1～{maximum} 天之间（§5.4 延长跟进最长 "
            f"{maximum} 天，可在系统设置 crm_recycle_extend_max_days 调整）")
    return days


def review(candidate_id, decision, actor=None, reason="", release_reason="",
           extend_days=None, target_user=None, transfer_reason=""):
    """复核一条回收候选（§5.4 三选一），返回闭环后的候选行。

    ``decision``：``released`` / ``extended`` / ``reassigned``。
    ``reason``：复核理由（§5.4 要求记录；三选一都必填）。
    释放走 ``customer_transfer_service.release``（表 5-4 字典编码），
    改派走 ``customer_transfer_service.transfer``（写归属流水）。
    幂等：已复核的候选再次提交被拒绝。
    """
    actor = actor or current_user
    decision = (decision or "").strip()
    if decision not in rules.RECYCLE_DECISIONS:
        raise RecycleError(
            "复核结论必须是三选一（释放回池 / 延长跟进 / 改派他人），"
            f"收到 {decision!r}")

    reason_text = (reason or "").strip()
    if not reason_text:
        raise RecycleError("复核必须填写理由（V1.3 §5.4：复核结论需记录复核人、"
                           "结论、理由与新期限或接收人）")

    row = _locked_candidate(candidate_id)
    if row is None:
        raise RecycleError("回收候选不存在")
    if row.review_result != rules.REVIEW_PENDING:
        raise RecycleError(
            "该回收候选已复核（"
            f"{rules.REVIEW_RESULT_LABELS.get(row.review_result, row.review_result)}）"
            "，不能重复复核")

    customer = _locked_customer(row.customer_id)
    if customer is None or customer.is_deleted:
        raise RecycleError("客户不存在或已删除，不能复核")

    ctx = build_permission_context(actor)
    try:
        # 统一数据范围出口：释放与改派都会写客户归属，复核前先按 PK-07
        # 同口径校验客户；单条入口仍保持既有的权限不足 403 语义。
        scope_guard.assert_all_in_scope(customer, ctx)
    except scope_guard.ScopeViolationError as exc:
        _deny(str(exc))
    if not can_review_customer(customer, ctx=ctx):
        _deny("无权复核该客户的回收候选（V1.3 权限表：员工禁止、"
              "部门经理限本部门、总经理允许）")

    # §5.4：复核前客户状态一律不动；动作前记录原值，供断言与留痕。
    before_status = customer.pool_status
    before_owner = customer.owner_id
    now = datetime.now()
    row.reviewer_id = _actor_id(actor)
    row.reviewer_name = user_name(_actor_id(actor)) or _actor_name(actor)
    row.reviewed_at = now
    old_owner = db.session.get(User, customer.owner_id) if customer.owner_id else None
    dept_manager = _dept_manager(customer)
    # R2-11 收件人（§5.4 复核结论知会原主负责人与归属部门经理；改派另知会接收人）。
    # 去重后登记，避免同一人收到两条。
    recipients, seen_ids = [], set()
    for user in (old_owner, dept_manager,
                 target_user if decision == rules.REVIEW_REASSIGNED else None):
        uid = getattr(user, "id", None)
        if uid is None or uid in seen_ids:
            continue
        seen_ids.add(uid)
        recipients.append(user)

    def _record(result, detail):
        """候选闭环 + 操作日志 + 站内待办，全部并入当前事务（由分支动作统一提交）。

        这样「候选已闭环」与「客户状态变更」要么一起成功、要么一起回滚，
        不会出现"候选闭环了但客户没动"的中间态。
        """
        row.review_result = result
        write_log("复核回收候选", "客户", customer.customer_no, detail,
                  operator=_actor_name(actor))
        for user in recipients:
            _notify(user, EVENT_REVIEW_DONE, customer)

    if decision == rules.REVIEW_RELEASED:
        try:
            code = pool_rules.require_release_reason(release_reason)
        except pool_rules.PoolRuleError as exc:
            raise RecycleError(str(exc)) from None
        row.new_deadline = None
        _record(rules.REVIEW_RELEASED,
                f"结论=释放回池；释放原因={code}"
                f"（{pool_rules.release_reason_label(code)}）；理由：{reason_text}")
        from services import customer_transfer_service as flow

        try:
            # 复用已审计的释放路径（表 5-4 字典编码 + 归属流水 + 操作日志），
            # 内部 commit 会把上面的候选闭环、日志与待办一并落库。
            flow.release(
                customer, actor=actor, reason=code,
                note=f"回收候选复核释放（理由：{reason_text}）",
            )
        except flow.TransferError as exc:
            raise RecycleError(str(exc)) from None

    elif decision == rules.REVIEW_EXTENDED:
        if _extended_times(customer.id, exclude_id=row.id):
            raise RecycleError(
                "该客户已延长跟进过一次，不可再次延长（V1.3 §5.4：延长跟进"
                f"最长 {crm_recycle_extend_max_days()} 天且只可续一次）"
                "——请选择释放回池或改派他人")
        days = parse_extend_days(extend_days)
        row.new_deadline = now + timedelta(days=days)
        # 延长跟进**只动候选表**：客户阶段/归属/池状态全部不变（§5.4）
        _record(rules.REVIEW_EXTENDED,
                f"结论=延长跟进；新期限={row.new_deadline:%Y-%m-%d}"
                f"（{days} 天）；理由：{reason_text}")
        db.session.commit()

    else:  # reassigned
        if target_user is None or getattr(target_user, "id", None) is None:
            raise RecycleError("改派他人必须选择接收人")
        if target_user.id == customer.owner_id:
            raise RecycleError("接收人不能是原主负责人")
        if (getattr(target_user, "status", "") or "") == "停用":
            raise RecycleError(f"{target_user.real_name or target_user.username} "
                               "账号已停用，不能作为接收人")
        if ctx.role == MANAGER and target_user.dept_id != ctx.dept_id:
            # 跨部门改派＝跨部门移交，仅总经理可操作（V1.3 表 3-3）
            _deny("部门经理只能改派到本部门员工；跨部门改派请由总经理操作")
        move_reason = pool_rules.normalize_optional_reason(
            transfer_reason or DEFAULT_REASSIGN_REASON, pool_rules.TRANSFER_REASONS)
        if not move_reason:
            raise RecycleError(
                f"改派原因「{transfer_reason}」不在移交原因字典内（V1.3 R3-6）")
        row.new_deadline = None
        _record(rules.REVIEW_REASSIGNED,
                f"结论=改派他人；接收人={target_user.real_name}"
                f"；移交原因={move_reason}；理由：{reason_text}")
        from services import customer_transfer_service as flow

        try:
            # 复用已审计的移交路径（归属流水 + 操作日志），内部 commit。
            flow.transfer(
                customer, target_user, actor=actor, reason=move_reason,
                note=f"回收候选复核改派（理由：{reason_text}）",
            )
        except flow.TransferError as exc:
            raise RecycleError(str(exc)) from None

    # §5.4 断言式保护：「延长跟进」只写候选表，客户阶段/归属/池状态一律不变。
    # 释放与改派是人工决定的归属动作（本就该改），不在此断言范围内。
    if decision == rules.REVIEW_EXTENDED:
        assert customer.owner_id == before_owner, "延长跟进不得改主负责人"
        assert customer.pool_status == before_status, "延长跟进不得改池状态"

    return row


def reviewable_query(ctx=None, user=None, status=None):
    """按数据范围取回收候选列表：总经理与超管全部、部门经理本部门（员工禁止）。

    超管不受部门限制（2026-12-08 客户裁定），与 ``can_review_list`` 同口径：
    否则会出现「超管进得去列表页、却看不到任何候选行」的假状态。
    """
    ctx = ctx if ctx is not None else build_permission_context(user or current_user)
    query = CustomerRecycleCandidate.query.join(
        Customer, Customer.id == CustomerRecycleCandidate.customer_id)
    if ctx.role in (SUPER, GM):
        pass
    elif ctx.role == MANAGER:
        if ctx.dept_id is None:
            query = query.filter(false())
        else:
            query = query.filter(Customer.dept_id == ctx.dept_id)
    else:
        query = query.filter(false())
    if status:
        query = query.filter(CustomerRecycleCandidate.review_result == status)
    return query


def list_rows(ctx=None, user=None, status=None, limit=200):
    """列表页行数据：候选 + 客户 + 期限状态（模板不做任何业务计算）。"""
    rows = reviewable_query(ctx=ctx, user=user, status=status).order_by(
        CustomerRecycleCandidate.review_result.asc(),
        CustomerRecycleCandidate.due_at.asc(),
        CustomerRecycleCandidate.id.desc(),
    ).limit(limit).all()
    result = []
    for row in rows:
        status_info = deadline_status(row.customer) if row.customer else None
        result.append({
            "row": row,
            "customer": row.customer,
            "status": status_info,
            "trigger_label": rules.RECYCLE_TRIGGER_LABELS.get(
                row.trigger_type, row.trigger_type),
            "result_label": rules.REVIEW_RESULT_LABELS.get(
                row.review_result, row.review_result),
        })
    return result


def extend_max_days():
    """模板用：延长跟进上限（天）与「只可续一次」的提示口径。"""
    return crm_recycle_extend_max_days()


def deadline_days(stage):
    """模板用：某阶段的当前生效期限（天）——页面不写死数字（AGENTS §2.7）。"""
    return crm_stage_deadline_days(stage)


def stale_days():
    """模板用：停滞阈值（与 R5-3 同源，勿在页面写数字）。"""
    return crm_stale_days()


def settings_snapshot():
    """系统设置页回显用：期限/阈值/延期上限的当前生效值（模板不写数字）。"""
    return {
        "stale_days": crm_stale_days(),
        "lead_days": crm_stage_deadline_days(rules.STAGE_DEFAULT),
        "intent_days": crm_stage_deadline_days(rules.STAGE_INTENT),
        "deal_days": crm_stage_deadline_days(rules.STAGE_DEAL),
        "extend_max_days": crm_recycle_extend_max_days(),
        "followup_recent_days": crm_followup_recent_days(),
    }
