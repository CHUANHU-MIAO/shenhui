"""客户协办关系服务：添加 / 解除 / 离职批量解除 / 协办人列表（V1.3 表 3-2、R1-9、R3-7、R6-5）。

需求口径（V1.3 原文摘录）
------------------------
* 表 3-2：「**部门经理**可添加或解除**本部门客户**的协办人，被添加人收到**站内待办**并
  同步邮件提醒；**协办人不可自行退出**；**协办关系的每次变更写操作日志**。」
  本波按任务基线将主负责人设为主收件人，同时保留协办当事人的站内提示。
* 权限表：指定 / 解除协办人 —— 员工**禁止** / 部门经理**本部门** / 总经理**全部**。
* R1-9：协办人 **0～5 人，由上级添加**，协办人不可自行退出。
* R3-7：协办关系的增删**不影响归属变更流水**（本层绝不写 ``customer_transfers``）。
* R6-5：离职员工若为协办人，**仅解除协作关系并通知主负责人**，客户归属不变。
* R6-6：主负责人离职时接收人候选**优先展示其协办人**，并标注该客户的协办人数。

分层约定
--------
* 权限**在本层强制**（``can_manage_coowners`` + 写入口的 ``_require_manage``），
  前端隐藏按钮不构成权限控制（AGENTS §2.3）；路由只把
  :class:`CoownerPermissionError` 转成 403。
* 本层只碰 ``customer_co_owners``（软失效：``status='removed'``）、
  ``notification_logs`` 与 ``op_logs``，**不写任何归属/阶段流水**。
* 上限只统计 ``status='active'``：失效/历史协办不计入（口径见 README 报告）。
"""
from datetime import datetime

from flask_login import current_user
from sqlalchemy.exc import IntegrityError

from domain import customer_pool as pool_rules
from domain.context import GM, MANAGER, SUPER, role_of
from extensions import db
from models import Customer, CustomerCoOwner, User
from services import notification_service
from utils.audit import write_log
from utils.people import user_name

# 有效协办上限（V1.3 R1-9：0～5 人，由上级添加）。上限是基线硬约束，不做配置化。
MAX_ACTIVE_COOWNERS = 5

STATUS_ACTIVE = "active"
STATUS_REMOVED = "removed"

# 通知事件（notification_logs.event）与通道（notification_logs.channel）
EVENT_COOWNER_ADDED = "coowner.added"
EVENT_COOWNER_REMOVED = "coowner.removed"
CHANNEL_INAPP = "inapp"
CHANNEL_EMAIL = "email"
# 站内待办为主，邮件副本由通知投递作业异步发送与重试。
NOTIFY_CHANNELS = (CHANNEL_INAPP, CHANNEL_EMAIL)

# 兼容旧待办的 pending 状态；统一通知服务登记的主负责人站内待办使用 sent。
STATUS_PENDING = "pending"


class CoownerError(Exception):
    """协办用例失败：路由转成 flash，不暴露内部异常。"""


class CoownerPermissionError(CoownerError):
    """权限不足：路由必须转成 403（服务端强制，前端隐藏按钮不算数）。"""


def _actor_id(actor=None):
    actor = actor or current_user
    return getattr(actor, "id", None)


def _fail(message):
    """失败退出：先回滚（释放行锁），再抛业务错误。"""
    db.session.rollback()
    raise CoownerError(message)


def _deny(message):
    """权限失败退出：回滚后抛权限错误，路由转 403。"""
    db.session.rollback()
    raise CoownerPermissionError(message)


def _locked_customer(customer):
    """行锁取客户：增删期间该客户行被本事务独占，上限判定不被并发绕过。"""
    customer_id = getattr(customer, "id", None)
    if customer_id is None:
        return None
    return (
        db.session.query(Customer)
        .filter(Customer.id == customer_id)
        .with_for_update()
        .one_or_none()
    )


# ---------------------------------------------------------------------------
# 权限（表 3-2 / 权限表：员工禁止、部门经理本部门、总经理全部）
# ---------------------------------------------------------------------------

def can_manage_coowners(customer, actor=None) -> bool:
    """当前操作人是否可以指定/解除该客户的协办人。

    员工（含协办人本人）**禁止**；部门经理限**本部门客户**；总经理**全部**；
    超管**全部**（2026-12-08 客户裁定：超管参与业务、拥有最高权限、不受部门限制）。
    """
    actor = actor or current_user
    if customer is None or actor is None:
        return False
    if not getattr(actor, "is_authenticated", False):
        return False
    role = role_of(actor)
    if role in (SUPER, GM):
        return True
    if role == MANAGER:
        dept_id = getattr(actor, "dept_id", None)
        return dept_id is not None and getattr(customer, "dept_id", None) == dept_id
    return False


def _require_manage(customer, actor):
    """权限不足直接抛 :class:`CoownerPermissionError`（含可读原因）。"""
    if can_manage_coowners(customer, actor):
        return
    role = role_of(actor)
    if role == MANAGER:
        _deny("只能指定或解除本部门客户的协办人（V1.3 权限表）")
    _deny("员工无权指定或解除协办人，请由部门经理、总经理或超管操作（V1.3 权限表）")


def _require_target_in_scope(user, actor):
    """被添加员工必须在操作人的数据可见范围内（与信息可见权限口径一致）。

    * 总经理 / 超管：可跨部门添加任意在职员工；
    * 部门经理：仅可添加**本部门**在职员工（与 ``customer_visible`` 的
      ``customer.dept_id == ctx.dept_id`` 口径一致，不跨部门、不含子部门）。
    不越权是服务端强制，前端候选列表只是配合收窄。
    """
    role = role_of(actor)
    if role in (SUPER, GM):
        return
    if role == MANAGER:
        dept_id = getattr(actor, "dept_id", None)
        if dept_id is None or getattr(user, "dept_id", None) != dept_id:
            _deny("部门经理只能添加本部门员工为协办人（与数据可见范围一致）")
        return
    _deny("无权添加协办人")


def assignable_coowner_users(customer, actor=None):
    """当前操作人可为该客户选择的协办员工候选（模板下拉与 add_coowner 共用口径）。

    无协办管理权限返回空列表；部门经理仅返回本部门在职员工；总经理/超管返回
    全部在职员工。候选列表用于界面收窄，最终写入仍在 :func:`add_coowner` 校验。
    """
    actor = actor or current_user
    if not can_manage_coowners(customer, actor):
        return []
    users = User.query.filter_by(status="启用").all()
    role = role_of(actor)
    if role in (SUPER, GM):
        selected = users
    elif role == MANAGER:
        dept_id = getattr(actor, "dept_id", None)
        selected = [
            u for u in users
            if dept_id is not None and getattr(u, "dept_id", None) == dept_id
        ]
    else:
        selected = []
    return sorted(selected, key=lambda u: (u.real_name or u.username, u.id))


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def coowner_count(customer) -> int:
    """有效协办人数（只数 ``status='active'``；失效/历史协办不计入上限）。"""
    return (
        db.session.query(CustomerCoOwner)
        .filter(
            CustomerCoOwner.customer_id == customer.id,
            CustomerCoOwner.status == STATUS_ACTIVE,
        )
        .count()
    )


def list_coowners(customer):
    """有效协办关系列表（按添加时间正序，供详情页展示）。"""
    return (
        db.session.query(CustomerCoOwner)
        .filter(
            CustomerCoOwner.customer_id == customer.id,
            CustomerCoOwner.status == STATUS_ACTIVE,
        )
        .order_by(CustomerCoOwner.added_at.asc(), CustomerCoOwner.id.asc())
        .all()
    )


def coowner_user_ids(customer) -> set:
    """有效协办人的 user_id 集合（移交候选标注协办身份用，R6-6）。"""
    return {
        row.user_id
        for row in db.session.query(CustomerCoOwner.user_id).filter(
            CustomerCoOwner.customer_id == customer.id,
            CustomerCoOwner.status == STATUS_ACTIVE,
        ).all()
    }


def order_handover_candidates(customer, candidates):
    """R6-6：移交接收人候选**优先展示该客户的协办人**，其余保持传入顺序。

    ``sorted`` 稳定排序：非协办候选的相对顺序不变。
    """
    ids = coowner_user_ids(customer)
    return sorted(candidates, key=lambda user: 0 if user.id in ids else 1)


# ---------------------------------------------------------------------------
# 通知登记（D38：notification_logs 全仓零写入，本波打通站内待办）
# ---------------------------------------------------------------------------

def _notify(user, event, customer, *, channels=NOTIFY_CHANNELS,
            status_pending=False):
    """通过统一通知服务登记协办变更，由业务用例统一提交。"""
    if user is None or getattr(user, "id", None) is None:
        return []
    rows = notification_service.emit(
        event,
        "customer",
        getattr(customer, "customer_no", None),
        user,
        "客户协办关系已变更",
        "客户协办关系发生变更，请登录平台查看。",
        f"/customers/{getattr(customer, 'id', '')}",
        channels=channels,
    )
    if status_pending:
        for row in rows:
            if row.channel == CHANNEL_INAPP:
                row.status = STATUS_PENDING
    return rows


# ---------------------------------------------------------------------------
# 增删用例
# ---------------------------------------------------------------------------

def add_coowner(customer, user, actor=None):
    """添加协办人（表 3-2）：写协办关系 + 站内待办 + 操作日志，不写归属流水。

    拒绝口径：非私有客户 / 主负责人本人 / 停用账号 / 已是有效协办 /
    有效协办已达 5 人（第 6 个明确拒绝）。权限见 :func:`can_manage_coowners`；
    被添加员工还须落在操作人数据可见范围内（部门经理仅本部门员工，总经理/超管
    可跨部门），口径见 :func:`_require_target_in_scope`。
    """
    actor = actor or current_user
    customer = _locked_customer(customer)
    if customer is None:
        return _fail("客户不存在")
    _require_manage(customer, actor)
    if customer.pool_status != pool_rules.PRIVATE:
        return _fail("只有私有客户可以设置协办人")
    if user is None or getattr(user, "id", None) is None:
        return _fail("协办人无效")
    if user.id == customer.owner_id:
        return _fail("主负责人不能同时作为该客户的协办人（主负责人任一时刻唯一）")
    _require_target_in_scope(user, actor)
    if (getattr(user, "status", "") or "") == "停用":
        return _fail(f"{user.real_name or user.username} 账号已停用，不能作为协办人")

    existing = (
        db.session.query(CustomerCoOwner)
        .filter(
            CustomerCoOwner.customer_id == customer.id,
            CustomerCoOwner.user_id == user.id,
            CustomerCoOwner.status == STATUS_ACTIVE,
        )
        .first()
    )
    if existing is not None:
        return _fail(f"{user.real_name or user.username} 已是该客户的有效协办人")

    count = coowner_count(customer)
    if count >= MAX_ACTIVE_COOWNERS:
        return _fail(
            f"协办人已达上限（最多 {MAX_ACTIVE_COOWNERS} 人，当前 {count} 人）；"
            "请先解除一名协办人再添加"
        )

    row = CustomerCoOwner(
        customer_id=customer.id,
        user_id=user.id,
        status=STATUS_ACTIVE,
        added_by=_actor_id(actor),
        added_at=datetime.now(),
    )
    db.session.add(row)
    owner = customer.owner or (
        db.session.get(User, customer.owner_id) if customer.owner_id else None
    )
    _notify(
        owner, EVENT_COOWNER_ADDED, customer,
        channels=(CHANNEL_INAPP, CHANNEL_EMAIL),
    )
    if owner is not None and owner.id != user.id:
        _notify(
            user, EVENT_COOWNER_ADDED, customer,
            channels=(CHANNEL_INAPP,), status_pending=True,
        )
    write_log(
        "添加协办人", "客户", customer.customer_no,
        f"协办人：{user.real_name or user.username}"
        f"（第 {count + 1}/{MAX_ACTIVE_COOWNERS} 名）",
        operator=user_name(_actor_id(actor)),
    )
    try:
        db.session.commit()
    except IntegrityError:
        # 并发兜底：部分唯一索引 ux_customer_co_owners_active 拦下重复有效协办
        db.session.rollback()
        raise CoownerError("该员工已是本客户的有效协办人") from None
    return row


def remove_coowner(customer, user, actor=None):
    """解除协办人（表 3-2）：软失效（``status='removed'``）+ 通知 + 操作日志。

    「协办人不可自行退出」在服务端强制：**解除自己**一律拒绝（即使操作人有管理角色）。
    """
    actor = actor or current_user
    customer = _locked_customer(customer)
    if customer is None:
        return _fail("客户不存在")
    if user is None or getattr(user, "id", None) is None:
        return _fail("协办人无效")
    if user.id == _actor_id(actor):
        return _deny("协办人不可自行退出，请由部门经理或总经理解除（V1.3 表 3-2）")
    _require_manage(customer, actor)

    row = (
        db.session.query(CustomerCoOwner)
        .filter(
            CustomerCoOwner.customer_id == customer.id,
            CustomerCoOwner.user_id == user.id,
            CustomerCoOwner.status == STATUS_ACTIVE,
        )
        .first()
    )
    if row is None:
        return _fail(f"{user.real_name or user.username} 不是该客户的有效协办人")

    row.status = STATUS_REMOVED
    row.removed_by = _actor_id(actor)
    row.removed_at = datetime.now()
    owner = customer.owner or (
        db.session.get(User, customer.owner_id) if customer.owner_id else None
    )
    _notify(
        owner, EVENT_COOWNER_REMOVED, customer,
        channels=(CHANNEL_INAPP, CHANNEL_EMAIL),
    )
    if owner is not None and owner.id != user.id:
        _notify(
            user, EVENT_COOWNER_REMOVED, customer,
            channels=(CHANNEL_INAPP,), status_pending=True,
        )
    write_log(
        "解除协办人", "客户", customer.customer_no,
        f"协办人：{user.real_name or user.username}",
        operator=user_name(_actor_id(actor)),
    )
    db.session.commit()
    return row


def remove_all_for_user(user, actor=None, reason=""):
    """离职联动（R6-5，供 W6 离职处置调用）：解除该员工**全部**有效协办关系。

    * 只软失效 ``customer_co_owners``，客户 **owner_id 不变、不写归属流水**；
    * 每个受影响的客户**通知其主负责人**；
    * 每次变更写操作日志（表 3-2）。
    ``reason`` 是离职处置的归因文本（记进操作日志明细；V1.3 未定义编码表）。
    """
    actor = actor or current_user
    if user is None or getattr(user, "id", None) is None:
        raise CoownerError("离职员工无效")

    rows = (
        db.session.query(CustomerCoOwner)
        .filter(
            CustomerCoOwner.user_id == user.id,
            CustomerCoOwner.status == STATUS_ACTIVE,
        )
        .with_for_update()
        .all()
    )
    now = datetime.now()
    removed = 0
    for row in rows:
        customer = db.session.get(Customer, row.customer_id)
        row.status = STATUS_REMOVED
        row.removed_by = _actor_id(actor)
        row.removed_at = now
        if customer is not None:
            owner = db.session.get(User, customer.owner_id) if customer.owner_id else None
            if owner is not None and owner.id != user.id:
                _notify(
                    owner, EVENT_COOWNER_REMOVED, customer,
                    channels=(CHANNEL_INAPP,), status_pending=True,
                )
            write_log(
                "解除协办人（离职联动）", "客户", customer.customer_no,
                f"协办人 {user.real_name or user.username} 离职，解除协办关系"
                + (f"（原因：{reason}）" if reason else "")
                + f"；主负责人：{customer.owner_name or '—'}",
                operator=user_name(_actor_id(actor)),
            )
        removed += 1
    # 无有效协办也要提交：SELECT ... FOR UPDATE 已开启事务。
    db.session.commit()
    return removed
