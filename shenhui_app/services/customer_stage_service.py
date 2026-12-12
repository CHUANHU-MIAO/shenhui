"""客户阶段流转服务（V1.3 §4 R1-5/R1-6/R1-13/R1-14、§4.5、表 4-3 无效分区）。

需求口径（``docs/archive/审计-§13关联关系与§八进展看板.md`` 第二节「阶段相关规则」逐字）
--------------------------------------------------------------------------------
* **R1-5** 阶段默认线索，随业务动作推进；**阶段变更写阶段流水，记录前后值、
  操作人、来源与原因**；一期不接合同与订单，阶段全部人工标记。
* **R1-6** **成交阶段由主负责人标记**，需同时填写**成交日期与判定依据**；
  部门经理可代本部门员工标记；**修改他人已标记的阶段须填写原因**。
* **R1-13** 阶段允许前向推进与回退（**成交回退意向、停业恢复活跃须部门经理
  确认**）；**线索直接判无效须填原因并进公共池无效分区**。
* **R1-14** **阶段与归属相互独立**：改阶段不改主负责人 / 归属部门
  （唯一例外是 R1-13 明令的「判无效 → 释放至公共池无效分区」，那是池动作，
  见 :func:`_enter_invalid_zone`）。
* **§4.5** 阶段字段、阶段流水与成交日期**同事务写入**，流水 ``source``
  一期固定 ``manual``。

分层与事务
----------
* 权限在**本层强制**（``utils.customer_scope.can_edit_customer``）：超管参与业务、
  拥有最高权限、不受部门限制（2026-12-08 客户裁定）；协办人不得改阶段；本部门
  经理与总经理可改（AGENTS §2.2/§2.3）。
* 一次变更 = 改 ``customers.stage``（成交另写 ``last_deal_date``）
  + 追加 1 行 ``customer_stage_history`` + 1 行 ``op_logs``，**一次提交**；
  ``commit=False`` 供调用方把阶段升级并进自己的事务（R5-4 的进展+升级）。
* 判无效走 ``customer_transfer_service.release``（复用已审计的释放路径：
  清归属、写归属流水、写操作日志），阶段字段与阶段流水在该次提交里一并落库。
"""
from __future__ import annotations

from flask_login import current_user

from domain import customer as rules
from domain import customer_pool as pool_rules
from domain.context import GM, MANAGER
from extensions import db
from models import Customer, CustomerStageHistory
from utils.audit import write_log
from utils.context_factory import build_permission_context
from utils.customer_scope import can_edit_customer
from utils.dateutil_cn import parse_cn_date
from utils.people import user_name

# §4.5：一期阶段流水来源固定 manual（合同/订单驱动属 P2）。
SOURCE_MANUAL = "manual"

# R1-13：「判无效 → 释放至公共池无效分区」的默认释放原因编码。
# 表 5-4 里属「无效客户区」的只有 NO_DEMAND / WRONG_INDUSTRY，
# 这里默认「客户无需求」，调用方可显式传入另一个无效区编码。
DEFAULT_INVALID_RELEASE_REASON = "NO_DEMAND"

ACTION_CHANGE_STAGE = "阶段变更"
OBJECT_TYPE = "客户"

# 语义化常量（模板/测试据此断言，勿改字面量）
STAGE_DEAL = rules.STAGE_DEAL
STAGE_INVALID = rules.STAGE_INVALID


class StageError(Exception):
    """阶段用例失败：调用方转成 flash / 400，不暴露内部异常。"""


class StagePermissionError(StageError):
    """权限不足：路由必须转成 403（服务端强制，前端隐藏按钮不算数）。"""


def _actor_id(actor=None):
    actor = actor or current_user
    return getattr(actor, "id", None)


def _actor_name(actor=None):
    actor = actor or current_user
    return (getattr(actor, "real_name", None)
            or getattr(actor, "username", None) or "系统")


def _fail(message):
    """失败退出：先回滚（释放行锁与未提交写入），再抛业务错误。"""
    db.session.rollback()
    raise StageError(message)


def _deny(message):
    db.session.rollback()
    raise StagePermissionError(message)


# ---------------------------------------------------------------------------
# 权限
# ---------------------------------------------------------------------------

def _context(actor=None, ctx=None):
    if ctx is not None:
        return ctx
    return build_permission_context(actor or current_user)


def can_change_stage(customer, ctx=None, actor=None) -> bool:
    """当前上下文能否变更该客户阶段（服务端权威判定，模板显隐复用同一函数）。

    超管不设专属闸门：2026-12-08 客户裁定「超管参与业务、拥有最高权限、不受部门
    限制」，其权限由 ``can_edit_customer`` 直接判定（对 super 返回 True）。
    """
    ctx = _context(actor, ctx)
    if customer is None or getattr(customer, "is_deleted", False):
        return False
    return bool(can_edit_customer(customer, ctx))


def _is_manager_confirmer(customer, ctx) -> bool:
    """R1-13 的「部门经理确认」权威判定：本部门经理或总经理。"""
    if ctx.role == GM:
        return True
    if ctx.role == MANAGER:
        return customer.dept_id is not None and customer.dept_id == ctx.dept_id
    return False


def _latest_history(customer):
    return (
        CustomerStageHistory.query
        .filter_by(customer_id=customer.id)
        .order_by(CustomerStageHistory.created_at.desc(),
                  CustomerStageHistory.id.desc())
        .first()
    )


def _marked_by_other(customer, actor_id) -> bool:
    """当前阶段是否由**他人**标记（R1-6「修改他人已标记的阶段」的判定口径）。

    * 有阶段流水：看最近一次是谁写的；操作人不是本次操作人 → 他人已标记。
    * 没有阶段流水：建档/导入时直接给了非默认阶段（如建档即成交）也属"已标记"；
      仍是默认「线索」则视为尚未标记（部门经理代标记无需原因）。
    """
    latest = _latest_history(customer)
    if latest is not None:
        return getattr(latest, "operator_id", None) != actor_id
    return (customer.stage or rules.STAGE_DEFAULT) != rules.STAGE_DEFAULT


def _requires_reason(customer, actor_id, target_stage) -> bool:
    """R1-13 判无效必填原因；R1-6 修改他人已标记的阶段必填原因。"""
    if rules.stage_requires_reason(customer.stage, target_stage):
        return True
    if actor_id == getattr(customer, "owner_id", None):
        return False            # 主负责人改自己的阶段无需原因
    return _marked_by_other(customer, actor_id)


def require_deal_evidence(deal_date, basis):
    """R1-6：标记成交必须同时填**成交日期与判定依据**（唯一实现点，勿复制）。

    返回解析后的成交日期（``datetime.date``）；缺任一项抛 :class:`StageError`。
    建档路径（``customer_service.create_customer``）与变更路径
    （:func:`change_stage`）共用本函数，避免两套口径漂移。
    """
    deal = parse_cn_date(deal_date)
    if deal is None:
        raise StageError("标记成交必须填写成交日期（V1.3 R1-6）")
    if not (basis or "").strip():
        raise StageError("标记成交必须填写判定依据（V1.3 R1-6）")
    return deal


# ---------------------------------------------------------------------------
# 判无效 → 公共池「无效客户区」（R1-13 / 表 4-3）
# ---------------------------------------------------------------------------

def _enter_invalid_zone(customer, actor, reason_code, note):
    """把判无效的客户释放进公共池「无效客户区」（复用释放服务，单次提交）。

    R1-14「改阶段不改归属」在此让位于 R1-13 的明文要求：判无效必须释放至公共池
    无效分区。释放是**池动作**（清空主负责人与协办、写归属变更流水），不是阶段
    字段顺带改归属；普通阶段变更（含成交回退）绝不触碰归属。

    返回是否已在本函数内提交（``release()`` 自带 commit）。
    """
    from services import customer_transfer_service as transfer_svc

    code = (reason_code or DEFAULT_INVALID_RELEASE_REASON).strip().upper()
    if code not in pool_rules.INVALID_ZONE_CODES:
        _fail("判无效的释放原因必须是无效客户区编码（表 5-4："
              + "、".join(pool_rules.INVALID_ZONE_CODES) + "）")
    if customer.pool_status == pool_rules.PRIVATE:
        try:
            # release() 内部 commit：本次会话里已排队的阶段字段与阶段流水
            # 会随它一起落库（同一事务），失败则整体回滚（_fail 已 rollback）。
            transfer_svc.release(
                customer, actor=actor, reason=code,
                note=note or "阶段判定为无效，释放至公共池无效客户区（R1-13）",
            )
        except transfer_svc.TransferError as exc:
            _fail(str(exc))
        return True
    if customer.pool_status == pool_rules.PUBLIC:
        # 已在公共池：只补释放原因（仍须是无效区编码），不动归属字段
        customer.release_reason = code
        return False
    _fail("已锁定客户不能判定为无效，请先解锁")


# ---------------------------------------------------------------------------
# 主用例
# ---------------------------------------------------------------------------

def change_stage(customer, target_stage, actor=None, *, reason="", deal_date=None,
                 basis="", manager_confirmed=False, release_reason="",
                 source=SOURCE_MANUAL, ctx=None, commit=True):
    """变更客户阶段：校验 → 改阶段（成交写成交日期）→ 写阶段流水 → 写日志。

    参数
    ----
    customer           目标客户（须未逻辑删除）
    target_stage       目标阶段（线索/意向/成交/流失/停业/无效）
    actor              操作人（默认 Flask-Login 当前用户）
    reason             变更原因（概览原因；R1-6/R1-13 的必填场景由本函数强制）
    deal_date          成交日期（标记成交必填，R1-6）
    basis              判定依据（标记成交必填，R1-6）
    manager_confirmed  回退确认开关（R1-13：成交→意向、停业→活跃；
                       **且操作人必须确为**本部门经理或总经理，开关本身不可伪造）
    release_reason     判无效时的释放原因编码（默认 NO_DEMAND，须属无效客户区）
    source             流水来源，一期固定 ``manual``（§4.5）
    ctx                权限上下文（缺省按 actor 构造）
    commit             是否在本函数内提交；``False`` 供调用方并入自己的事务
                       （只允许用于非判无效的变更）

    返回
    ----
    ``CustomerStageHistory`` 新行；目标阶段与当前阶段相同时返回 ``None``（幂等，
    不写流水、不写日志）。校验失败抛 :class:`StageError`（权限类抛
    :class:`StagePermissionError`，由路由转 403）。
    """
    actor = actor or current_user
    ctx = _context(actor, ctx)
    actor_id = _actor_id(actor)

    if customer is None or getattr(customer, "is_deleted", False):
        _fail("客户不存在或已删除，不能变更阶段")

    target = rules.normalize_stage(target_stage)
    if target is None:
        _fail(f"客户阶段「{target_stage}」不在允许范围（"
              + "、".join(rules.CUSTOMER_STAGES) + "）")

    from_stage = (customer.stage or rules.STAGE_DEFAULT)
    if target == from_stage:
        # 幂等：没有变更就不留流水（TC-P0-06-001「六值均可写入」包含同值场景）
        return None

    # ---- 权限（R1-6：成交由主负责人标记、经理可代本部门员工；协办人 403）
    if not can_change_stage(customer, ctx=ctx, actor=actor):
        _deny("无权变更该客户阶段（V1.3 R1-6：成交由主负责人标记，"
              "部门经理可代本部门员工标记；超管不受部门限制，协办人不参与）")

    # ---- R1-6：成交需成交日期 + 判定依据（与建档路径共用 require_deal_evidence）
    deal = None
    if rules.stage_requires_deal_evidence(target):
        try:
            deal = require_deal_evidence(deal_date, basis)
        except StageError as exc:
            _fail(str(exc))

    # ---- R1-13：回退须部门经理确认（开关 + 角色双重要求，缺一不可）
    if rules.stage_requires_manager_confirm(from_stage, target):
        if not manager_confirmed:
            _fail(f"「{from_stage} → {target}」属阶段回退，须部门经理确认"
                  "（V1.3 R1-13）")
        if not _is_manager_confirmer(customer, ctx):
            _deny("「{0} → {1}」的回退确认只能由本部门经理或总经理作出"
                  "（V1.3 R1-13），当前操作人无确认权限".format(from_stage, target))

    # ---- 原因必填（R1-13 判无效 / R1-6 修改他人已标记的阶段）
    reason_text = (reason or "").strip()
    if _requires_reason(customer, actor_id, target) and not reason_text:
        if rules.stage_requires_reason(from_stage, target):
            _fail("判定为无效必须填写原因（V1.3 R1-13）")
        _fail("修改他人已标记的阶段必须填写原因（V1.3 R1-6）")

    # ---- 写入（阶段字段 + 成交日期 + 阶段流水 + 操作日志）
    old_dept_id = customer.dept_id
    old_owner_id = customer.owner_id
    customer.stage = target
    if deal is not None:
        customer.last_deal_date = deal

    history = CustomerStageHistory(
        customer_id=customer.id,
        from_stage=from_stage,
        to_stage=target,
        source=source,
        operator_id=actor_id,
        operator_name=user_name(actor_id) or _actor_name(actor),
        reason=reason_text or None,
    )
    db.session.add(history)

    detail = f"{from_stage} → {target}"
    if reason_text:
        detail += f"；原因：{reason_text}"
    if basis:
        detail += f"；判定依据：{basis.strip()}"
    if deal is not None:
        detail += f"；成交日期：{deal.isoformat()}"
    if rules.stage_requires_manager_confirm(from_stage, target):
        detail += "；部门经理已确认（R1-13）"
    write_log(ACTION_CHANGE_STAGE, OBJECT_TYPE, customer.customer_no, detail,
              operator=_actor_name(actor))

    # ---- R1-13：判无效 → 公共池无效客户区（该次 release 提交本次全部写入）
    if target == rules.STAGE_INVALID:
        if not commit:
            _fail("判无效会触发释放流程，不能用 commit=False 并入调用方事务")
        if not _enter_invalid_zone(customer, actor, release_reason, None):
            db.session.commit()
    elif commit:
        db.session.commit()
    else:
        db.session.flush()

    # ---- R1-14 断言式保护：普通阶段变更绝不改归属（判无效另有明文例外）
    if target != rules.STAGE_INVALID:
        assert customer.owner_id == old_owner_id, "R1-14：改阶段不得改主负责人"
        assert customer.dept_id == old_dept_id, "R1-14：改阶段不得改归属部门"

    return history


def history_rows(customer, limit=None):
    """阶段流水（时间倒序）：详情页「阶段变更」卡片用。"""
    query = (
        CustomerStageHistory.query
        .filter_by(customer_id=customer.id)
        .order_by(CustomerStageHistory.created_at.desc(),
                  CustomerStageHistory.id.desc())
    )
    if limit:
        query = query.limit(limit)
    return query.all()


def latest_change(customer):
    """最近一次阶段变更（模板展示「上一阶段 → 当前阶段」）。"""
    return _latest_history(customer)


def deal_date_required(target_stage):
    """模板显隐：目标阶段是否需要成交日期与判定依据。"""
    return rules.stage_requires_deal_evidence(target_stage)


def invalid_reason_options():
    """判无效时可选的释放原因（表 5-4 无效客户区）。"""
    return [
        {"code": code, "name": pool_rules.release_reason_label(code)}
        for code in pool_rules.INVALID_ZONE_CODES
    ]
