"""客户关联关系服务（V1.3 §13：F7-1~F7-5、R7-1~R7-8、A-13.1~A-13.7）。

需求口径（逐字来自 ``docs/reference/V1.3-需求提取.txt`` 1018-1102 行）
--------------------------------------------------------------
* F7-2 / R7-3：关系描述手填、**必填、上限 50 字**；**保存前必须经预览确认，
  未确认不落库**。
* F7-5 / R7-4：**按建立时的同一权限规则**解除；同一主负责人的两客户→该主负责人；
  同部门不同主负责人→部门经理；跨部门→总经理；其余角色 **403**。
* R7-1 / A-13.4：**双向单条** —— 只存一行（有序对 ``a < b``），
  卡片按 ``a = X OR b = X`` 两个方向命中同一张表，**不写冗余字段**。
* R7-2 / A-13.5：三项服务端校验 —— 操作人权限、对方客户在可见范围、
  该对客户无有效关联；另加「非自身」「对方是系统内已有客户」。
* R7-5：关联**不改变归属、不计业绩、不进入回收与健康度统计**；
  对方被释放到公共池或停业时卡片**保留并标注状态**。
* R7-6：单个客户有效关联**上限 20 条（可配置）**，达上限提示先解除。
* R7-7：建立 / 解除 / 描述变更各写 ``op_logs``，含**双方客户、操作人、原值、
  新值与时间**。
* R7-8：对方被**逻辑删除或合并**（合并也会置 ``is_deleted``）时，卡片置
  **「关联已失效」**，只留名称与关系，无详情入口。

分层约定
--------
* 权限在**本层强制**（``utils.customer_scope.can_create_relation`` 等），
  前端隐藏按钮不构成权限控制（AGENTS §2.3）；路由只把
  :class:`RelationPermissionError` 转成 403。
* **不落冗余字段**：卡片不缓存、不在 ``customers`` 上加列、不在关系行上存
  归属快照；可见性与可查看详情一律按**当前** ``owner_id`` / ``dept_id``
  实时重算（A-13.3）。
* 本层只碰 ``customer_relations`` 与 ``op_logs``：**不写** ``customer_transfers``
  / ``customer_stage_history`` / ``customer_followups`` / ``notification_logs``，
  因而天然不改归属、不计业绩、不进回收与健康度统计（R7-5）。
"""
from __future__ import annotations

from datetime import datetime

from flask_login import current_user
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from domain.context import MANAGER, STAFF, SUPER
from domain.customer_pool import PRIVATE
from extensions import db
from models import Customer, CustomerRelation, get_setting
from utils.audit import write_log
from utils.customer_scope import (can_create_relation, can_remove_relation,
                                  can_view_relation_detail, customer_visible)

# 关系行状态：有效 / 已解除（软失效，保留历史，AGENTS §2.8）
STATUS_ACTIVE = "active"
STATUS_REMOVED = "removed"

# R7-3：关系描述上限 50 字。**基线没写「可配置」**（R7-6 的 20 条才写了可配置），
# 故按硬约束落地；若要配置化，改这里 + SECTION_KEYS 一个键即可。
MAX_DESC_LEN = 50

# R7-6：单个客户有效关联上限 20 条（可配置，默认 20）。
DEFAULT_MAX_ACTIVE_RELATIONS = 20
MAX_RELATIONS_SETTING = "crm_relation_max"

# R7-7 操作日志动作名（模板/测试据此断言，勿改字面量）
ACTION_CREATE = "建立客户关联"
ACTION_REMOVE = "解除客户关联"
ACTION_UPDATE_DESC = "修改关联描述"
OBJECT_TYPE = "客户"

# R7-5 / R7-8 卡片状态标注
STATE_RELEASED = "已释放到公共池"
STATE_CLOSED = "已停业"
STATE_INVALID = "关联已失效"
STAGE_CLOSED = "停业"

# 统一的无权详情提示（A-13.2：一律同一句，不暴露记录是否存在）
DETAIL_DENIED_MESSAGE = "您无权查看该客户详情"


class RelationError(Exception):
    """关联用例失败：路由转成 flash，不暴露内部异常。"""


class RelationPermissionError(RelationError):
    """权限不足：路由必须转成 403（服务端强制，前端隐藏按钮不算数）。"""


def _actor_id(actor=None):
    actor = actor or current_user
    return getattr(actor, "id", None)


def _actor_name(actor=None):
    actor = actor or current_user
    return (getattr(actor, "real_name", None) or getattr(actor, "username", None)
            or "系统")


def _fail(message):
    """失败退出：先回滚（释放行锁），再抛业务错误。"""
    db.session.rollback()
    raise RelationError(message)


def _deny(message):
    """权限失败退出：回滚后抛权限错误，路由转 403。"""
    db.session.rollback()
    raise RelationPermissionError(message)


# ---------------------------------------------------------------------------
# 配置（R7-6 上限可配置）
# -------------------------------------------------------------------

def max_active_relations() -> int:
    """单个客户有效关联上限（系统设置 ``crm_relation_max``，默认 20）。

    非法值（空 / 非数字 / ≤0）一律回落到默认值，避免把上限配成 0 条或负数。
    """
    raw = get_setting(MAX_RELATIONS_SETTING, str(DEFAULT_MAX_ACTIVE_RELATIONS))
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_MAX_ACTIVE_RELATIONS
    return value if value > 0 else DEFAULT_MAX_ACTIVE_RELATIONS


# ---------------------------------------------------------------------------
# 查询（R7-1 / A-13.4 / A-13.7：两个方向命中同一张表）
# -------------------------------------------------------------------

def _pair_ids(a_id: int, b_id: int) -> tuple[int, int]:
    """有序对：``customer_a_id < customer_b_id``（与表上的 CHECK 约束同口径）。"""
    return (a_id, b_id) if a_id < b_id else (b_id, a_id)


def find_relation(x_id: int, y_id: int, *, active_only: bool = False):
    """取两客户之间的关系行（唯一有序对）；``active_only`` 只认有效行。"""
    a_id, b_id = _pair_ids(x_id, y_id)
    query = CustomerRelation.query.filter_by(customer_a_id=a_id, customer_b_id=b_id)
    if active_only:
        query = query.filter(CustomerRelation.status == STATUS_ACTIVE)
    return query.order_by(CustomerRelation.id.desc()).first()


def relations_of(customer, *, include_removed: bool = False):
    """某客户名下的全部关联（双向命中同一张表，不写冗余字段）。

    默认只返回有效行；``include_removed=True`` 连历史（已解除）一起返回。
    """
    cid = getattr(customer, "id", None)
    if cid is None:
        return []
    query = db.session.query(CustomerRelation).filter(or_(
        CustomerRelation.customer_a_id == cid,
        CustomerRelation.customer_b_id == cid,
    ))
    if not include_removed:
        query = query.filter(CustomerRelation.status == STATUS_ACTIVE)
    return query.order_by(
        CustomerRelation.created_at.asc(), CustomerRelation.id.asc()).all()


def count_active(customer) -> int:
    """有效关联条数（口径与 R7-6 上限一致：只数 ``status='active'``）。"""
    cid = getattr(customer, "id", None)
    if cid is None:
        return 0
    return db.session.query(CustomerRelation).filter(
        CustomerRelation.status == STATUS_ACTIVE,
        or_(CustomerRelation.customer_a_id == cid,
            CustomerRelation.customer_b_id == cid),
    ).count()


def counterpart(relation, customer):
    """关系行里「对方」客户对象；传入的客户不在该关系里时返回 None。"""
    cid = getattr(customer, "id", None)
    if relation is None or cid is None:
        return None
    if relation.customer_a_id == cid:
        return relation.customer_b
    if relation.customer_b_id == cid:
        return relation.customer_a
    return None


def search_customers(ctx, keyword, *, exclude_id=None, limit=20):
    """F7-1：按名称 / 税号检索**当前操作人可见范围内**的候选客户。

    只返回**私有**客户（公共池客户无归属，R7-4 的分级授权无法判定；
    与「卡片保留并标注」的 R7-5 不冲突 —— 那是关联建立之后发生的状态）。
    复用统一数据范围函数（``customer_query``），查询**下推到 SQL**。
    """
    from utils.customer_scope import customer_query

    query = customer_query(ctx, include_public=False, include_locked=False).filter(
        Customer.pool_status == PRIVATE)
    if exclude_id is not None:
        query = query.filter(Customer.id != exclude_id)
    text = (keyword or "").strip()
    if text:
        like = f"%{text}%"
        query = query.filter(or_(
            Customer.name.ilike(like),
            Customer.std_name.ilike(like),
            Customer.tax_no.ilike(like),
            Customer.customer_no.ilike(like),
        ))
    try:
        limit = max(1, min(int(limit), 50))
    except (TypeError, ValueError):
        limit = 20
    return query.order_by(Customer.name.asc(), Customer.id.asc()).limit(limit).all()


# -------------------------------------------------------------------
# 卡片行（A-13.1 / A-13.2 / A-13.3 / R7-5 / R7-8）
# -------------------------------------------------------------------

def relation_state_label(other) -> str:
    """卡片状态标注：失效 > 已释放到公共池 > 已停业（R7-5 / R7-8）。"""
    if other is None:
        return STATE_INVALID
    if getattr(other, "is_deleted", False):
        return STATE_INVALID
    if getattr(other, "pool_status", None) != PRIVATE:
        return STATE_RELEASED
    if (getattr(other, "stage", None) or "") == STAGE_CLOSED:
        return STATE_CLOSED
    return ""


def card_rows(customer, ctx):
    """客户详情页关联卡片行（**实时重算**，不缓存、不落冗余字段：A-13.3）。

    每行字段：
        relation_id / other / name / region / relation_desc / state_label
        invalid（R7-8：置「关联已失效」）→ region 清空、无详情入口
        can_view_detail（点详情再走一次归属校验：A-13.1）
        can_manage（按当前归属重算的建立/解除权限：F7-5）
    卡片是否出现由调用方对**本客户**的可见性决定（A-13.1 第一套校验）。
    """
    rows = relations_of(customer)
    # 批量取对方客户，避免逐行查库
    other_ids = []
    for relation in rows:
        other_ids.append(relation.customer_b_id
                         if relation.customer_a_id == customer.id
                         else relation.customer_a_id)
    others = {}
    if other_ids:
        others = {
            row.id: row
            for row in Customer.query.filter(Customer.id.in_(other_ids)).all()
        }
    result = []
    for relation in rows:
        other_id = (relation.customer_b_id if relation.customer_a_id == customer.id
                    else relation.customer_a_id)
        other = others.get(other_id)
        invalid = other is None or bool(getattr(other, "is_deleted", False))
        result.append({
            "relation_id": relation.id,
            "other": other,
            "other_id": other_id,
            "name": getattr(other, "name", None) or "（客户已不存在）",
            # R7-8：失效行只保留名称与关系，地区不再下发
            "region": "" if invalid else (getattr(other, "region", None) or ""),
            "relation_desc": relation.relation_desc,
            "created_at": relation.created_at,
            "invalid": invalid,
            "state_label": relation_state_label(other),
            "can_view_detail": (not invalid) and can_view_relation_detail(other, ctx),
            "can_manage": can_create_relation(customer, other, ctx) if other else False,
        })
    return result


# -------------------------------------------------------------------
# 建立（F7-1 / F7-2 / R7-1~R7-4 / R7-6 / R7-7 / A-13.4 / A-13.5）
# -------------------------------------------------------------------

def _locked_customer(customer):
    """行锁取客户：两个方向的客户行按 id 升序加锁，避免并发下上限被绕过/死锁。"""
    cid = getattr(customer, "id", None)
    if cid is None:
        return None
    return (db.session.query(Customer)
            .filter(Customer.id == cid)
            .with_for_update()
            .one_or_none())


def _validate_desc(desc):
    """R7-3：描述必填、上限 50 字（按字符数，非字节）。"""
    text = (desc or "").strip()
    if not text:
        raise RelationError("关系描述必填（V1.3 R7-3）")
    if len(text) > MAX_DESC_LEN:
        raise RelationError(
            f"关系描述最多 {MAX_DESC_LEN} 字，当前 {len(text)} 字（V1.3 R7-3）")
    return text


def create_relation(customer, other, desc, actor=None, *, confirmed=False):
    """建立关联（一条双向记录）：校验全过才写库，并写操作日志。

    ``confirmed`` 即「预览确认」标记（F7-2 / R7-3）：未确认一律不落库，
    保证直接调用服务或绕过前端都不可能跳过预览。
    """
    actor = actor or current_user
    customer, other, text = _prepare_relation(customer, other, desc, actor)

    # F7-2 / R7-3：保存前必须经预览确认，未确认不落库
    if not confirmed:
        _fail("请先预览「本客户 — 关系 — 关联客户」并确认后再保存（V1.3 F7-2 / R7-3）")

    a_id, b_id = _pair_ids(customer.id, other.id)
    a, b = (customer, other) if customer.id == a_id else (other, customer)
    row = CustomerRelation(
        customer_a_id=a_id,
        customer_b_id=b_id,
        relation_desc=text,
        status=STATUS_ACTIVE,
        created_by=_actor_id(actor),
        created_at=datetime.now(),
    )
    db.session.add(row)
    write_log(
        ACTION_CREATE, OBJECT_TYPE, a.customer_no,
        _pair_detail(a, b, f"关系描述「（无）」→「{text}」", _actor_name(actor)),
        operator=_actor_name(actor),
    )
    try:
        db.session.commit()
    except IntegrityError:
        # 并发兜底：部分唯一索引 ux_customer_relations_active_pair 拦下重复有效对
        db.session.rollback()
        raise RelationError("该对客户已有有效关联，请勿重复建立（V1.3 R7-2）") from None
    return row


def preview_relation(customer, other, desc, actor=None):
    """F7-2：预览「本客户 — 关系 — 关联客户」，**不落库**。

    与服务端写入走同一套校验（``_prepare_relation``），因此预览通过的内容
    在确认后必然可写入；预览本身不产生任何数据库写入。
    """
    actor = actor or current_user
    customer, other, text = _prepare_relation(customer, other, desc, actor)
    return {
        "self_id": customer.id,
        "self_name": customer.name,
        "other_id": other.id,
        "other_name": other.name,
        "desc": text,
    }


def _prepare_relation(customer, other, desc, actor):
    """R7-2 / R7-3 / R7-4 / R7-6 / A-13.5 的全部前置校验。

    返回 ``(customer, other, 规范化描述)``；任一项不过即抛
    :class:`RelationError`（业务拒绝）或 :class:`RelationPermissionError`（403）。
    """
    if getattr(customer, "id", None) is None:
        _fail("客户不存在")
    if getattr(other, "id", None) is None:
        _fail("请选择要关联的客户")
    # 两个客户行按 id 升序加锁：与反向建立并发时不会互相等待，上限判定也不被绕过
    locked = {}
    for target in sorted((customer, other), key=lambda row: row.id):
        row = _locked_customer(target)
        if row is None:
            _fail("客户不存在或已被删除")
        locked[row.id] = row
    customer, other = locked[customer.id], locked[other.id]

    # R7-2：不能是自身；必须是系统内已有客户
    if customer.id == other.id:
        _fail("不能把客户与自身关联（V1.3 R7-2）")
    if customer.is_deleted or other.is_deleted:
        _fail("已逻辑删除（或已合并）的客户不能建立关联（V1.3 R7-2 / R7-8）")

    # R7-4 / F7-5：按归属与部门分级授权（服务端强制）
    if not can_create_relation(customer, other, _ctx(actor)):
        _deny(_permission_reason(actor, customer, other))

    # A-13.5 第二项：对方客户必须在可见范围
    if not customer_visible(other, _ctx(actor)):
        _deny("对方客户不在您的可见范围内，不能建立关联")

    # R7-4 的判定前提：两侧都是有归属的私有客户
    if customer.pool_status != PRIVATE or other.pool_status != PRIVATE:
        _fail("只有私有客户可以建立关联（公共池客户请先认领，V1.3 R7-5）")

    text = _validate_desc(desc)

    # A-13.5 第三项：该对客户是否已有有效关联（R7-2 重复提交阻断）
    existing = find_relation(customer.id, other.id, active_only=True)
    if existing is not None:
        _fail(f"该对客户已有有效关联（关系：{existing.relation_desc}），"
              "请勿重复建立（V1.3 R7-2）")

    # R7-6：双向都要守上限 —— 一条记录同时挂在两个客户名下
    limit = max_active_relations()
    for side in (customer, other):
        count = count_active(side)
        if count >= limit:
            _fail(f"「{side.name}」的有效关联已达上限（{limit} 条，当前 {count} 条）；"
                  "请先解除一条关联再建立（V1.3 R7-6）")
    return customer, other, text


def remove_relation(relation, actor=None):
    """解除关联（F7-5 / R7-7）：同一权限规则解除、软失效、写操作日志。

    两侧卡片同时消失（同一行记录，两个方向查同一张表 → R7-1）。
    """
    actor = actor or current_user
    relation = _locked_relation(relation)
    if relation is None:
        _fail("关联记录不存在")
    a = db.session.get(Customer, relation.customer_a_id)
    b = db.session.get(Customer, relation.customer_b_id)
    if a is None or b is None:
        _fail("关联记录已损坏（客户不存在）")
    if relation.status != STATUS_ACTIVE:
        _fail("该关联已解除，无需重复操作")

    # F7-5：按建立时的同一权限规则解除
    if not can_remove_relation(relation, _ctx(actor)):
        _deny(_permission_reason(actor, a, b))

    old_desc = relation.relation_desc
    relation.status = STATUS_REMOVED
    relation.removed_by = _actor_id(actor)
    relation.removed_at = datetime.now()
    write_log(
        ACTION_REMOVE, OBJECT_TYPE, a.customer_no,
        _pair_detail(a, b, f"关系描述「{old_desc}」→「（已解除）」", _actor_name(actor)),
        operator=_actor_name(actor),
    )
    db.session.commit()
    return relation


def update_relation_desc(relation, desc, actor=None):
    """修改关系描述（R7-7）：权限同建立/解除，日志含原值与新值。"""
    actor = actor or current_user
    relation = _locked_relation(relation)
    if relation is None:
        _fail("关联记录不存在")
    a = db.session.get(Customer, relation.customer_a_id)
    b = db.session.get(Customer, relation.customer_b_id)
    if a is None or b is None:
        _fail("关联记录已损坏（客户不存在）")
    if relation.status != STATUS_ACTIVE:
        _fail("该关联已解除，不能再修改描述")
    if not can_remove_relation(relation, _ctx(actor)):
        _deny(_permission_reason(actor, a, b))

    text = _validate_desc(desc)
    old_desc = relation.relation_desc
    if text == (old_desc or "").strip():
        _fail("关系描述未变化，无需保存")
    relation.relation_desc = text
    write_log(
        ACTION_UPDATE_DESC, OBJECT_TYPE, a.customer_no,
        _pair_detail(a, b, f"关系描述「{old_desc}」→「{text}」", _actor_name(actor)),
        operator=_actor_name(actor),
    )
    db.session.commit()
    return relation


def _locked_relation(relation):
    rid = getattr(relation, "id", None)
    if rid is None:
        return None
    return (db.session.query(CustomerRelation)
            .filter(CustomerRelation.id == rid)
            .with_for_update()
            .one_or_none())


def _ctx(actor):
    """一次调用解析一次权限上下文（服务层不依赖请求上下文）。"""
    from utils.context_factory import build_permission_context
    return build_permission_context(actor)


def _pair_detail(a, b, change, operator):
    """R7-7 日志正文：双方客户（名称+编号）+ 原值/新值 + 操作人；时间取 ``op_logs.created_at``。"""
    return (f"双方客户：{a.name}（{a.customer_no}）↔ {b.name}（{b.customer_no}）；"
            f"{change}；操作人 {operator}")


def _permission_reason(actor, a, b):
    """给路由/flash 的可读原因（不改变 403 结论）。"""
    role = getattr(getattr(actor, "role", None), "name", "")
    if role == SUPER:
        return "系统管理员不参与业务操作，不能建立或解除客户关联（AGENTS §3.1）"
    if a.dept_id != b.dept_id:
        return "跨部门客户关联仅总经理可操作（V1.3 R7-4 / 表 13-3）"
    return ("同一主负责人的两个客户由该主负责人操作，同部门不同主负责人由部门经理"
            "操作（V1.3 R7-4）")


# -------------------------------------------------------------------
# 详情跳转（F7-4 / A-13.1 / A-13.2 / A-13.6）
# -------------------------------------------------------------------

def detail_target(relation, customer, ctx):
    """点「查看详情」时的归属校验（第二套校验）。

    返回 ``(other, error)``：有权 → ``(对方客户, None)``；无权 → ``(None, 说明)``。
    拒绝口径**统一**：记录不存在、不属于本客户、对方已失效、对方越权，
    四种情况返回同一句提示，不暴露其他记录是否存在（A-13.2）。
    """
    if relation is None or getattr(relation, "id", None) is None:
        return None, DETAIL_DENIED_MESSAGE
    if relation.status != STATUS_ACTIVE:
        return None, DETAIL_DENIED_MESSAGE
    other = counterpart(relation, customer)
    if other is None or other.id == customer.id:
        return None, DETAIL_DENIED_MESSAGE
    if other.is_deleted:
        return None, DETAIL_DENIED_MESSAGE
    if not can_view_relation_detail(other, ctx):
        return None, DETAIL_DENIED_MESSAGE
    return other, None
