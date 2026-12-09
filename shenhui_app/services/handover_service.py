"""人员交接：离职 / 转岗时把名下业务整批转给他人。

为什么单独做：
- 现在删账号只把 owner_id 置空，记录变"无主"——非超管只能靠部门范围看到，
  首页待办、到期提醒、责任人字段全部失效；
- 逐条进编辑页改负责人，几十条就不现实。
本模块把"合同 / 客户 / 时效文件 / 跟进记录"一次性转交，并写操作日志留痕。

客户归属流水（D46 / R3-3）
--------------------------
``apply`` 的「客户」分支改 ``owner_id`` / ``dept_id`` 时**必须**写
``customer_transfers``（与 ``customer_transfer_service.transfer`` 同口径），
否则归属变更不可追溯。逐条写、逐条失败明细见本模块的离职交接批次（R6-2/R6-3）。

离职交接批次（R6-2/R6-5/R6-6/R6-7 / D74/D75/D76）
-----------------------------------------------
* ``handover_candidates``：待交接清单，**优先展示其（主负责客户的）协办人**并标注
  该客户协办人数（R6-6），按客户价值与阶段排序（R6-2）；
* ``create_batch``：批次内生成快照（客户数），避免交接中客户被认领导致数字对不上；
* ``apply_batch_transfer`` / ``apply_batch_release``：复用
  ``customer_transfer_service`` 的批量**逐条**版本，失败条目单列原因；
* ``remove_all_coowners_for_user``：协办人离职只解除协作并通知主负责人，
  归属不变、不写归属流水（R6-5）；
* ``finalize_batch`` / ``confirm_batch``：生成交接清单（客户数/移交数/释放数/
  未处理数），部门经理确认归档（R6-7）。
"""
from datetime import datetime

from extensions import db
from models import (
    Contract, Customer, CustomerFollowup, CustomerTransfer, ExpiryItem,
    HandoverBatch, HandoverBatchItem, sync_customer_segment,
)
from utils import data_scope as scope_guard
from utils.audit import write_log
from utils.data_scope import ScopeViolationError

# (key, 名称, 说明) —— 顺序即页面展示顺序
SCOPES = [
    ("contracts", "合同", "改合同负责人与归属部门"),
    ("customers", "客户", "改客户责任人与归属部门"),
    ("expiry", "时效文件", "改时效文件责任人与保管部门"),
    ("followups", "跟进记录", "改跟进记录录入人（不涉及部门）"),
]
SCOPE_LABELS = {key: label for key, label, _ in SCOPES}
SCOPE_KEYS = [key for key, _label, _ in SCOPES]

# R6-2「按客户价值与阶段排序」：阶段越靠前价值越高（成交 > 意向 > 线索 > 其它）。
STAGE_ORDER = {
    "成交": 0, "意向": 1, "线索": 2, "流失": 3, "停业": 4, "无效": 5,
}


def counts(user_id):
    """离任人名下各类记录数量（用于交接前预览，也用删账号前的拦截）。"""
    if not user_id:
        return {key: 0 for key in SCOPE_KEYS}
    return {
        "contracts": Contract.query.filter_by(owner_id=user_id).count(),
        "customers": Customer.query.filter(
            Customer.owner_id == user_id,
            Customer.is_deleted.is_(False),
        ).count(),
        "expiry": ExpiryItem.query.filter_by(owner_id=user_id).count(),
        "followups": CustomerFollowup.query.filter_by(owner_id=user_id).count(),
    }


def pending_total(user_id):
    return sum(counts(user_id).values())


def apply(from_user, to_user, scopes, actor):
    """批量转交。返回 {key: 转交条数}。调用方负责事务边界内的校验。

    D46/R3-3：客户分支改归属时**写归属流水**（``customer_transfers``），
    与 ``customer_transfer_service`` 同口径（无条件取接收人部门；原部门进流水）。
    """
    scopes = [s for s in scopes if s in SCOPE_KEYS]
    name = to_user.real_name
    moved = {key: 0 for key in scopes}
    customer_rows = []
    if "customers" in scopes:
        # 客户范围必须在任何作用域写库前整体校验；否则合同先成功、客户批次
        # 再因越权失败，会留下半批次结果。
        customer_rows = Customer.query.filter(
            Customer.owner_id == from_user.id,
            Customer.pool_status == "private",
            Customer.is_deleted.is_(False),
        ).all()
        try:
            scope_guard.assert_all_in_scope(customer_rows, actor)
        except ScopeViolationError:
            db.session.rollback()
            raise

    if "contracts" in scopes:
        rows = Contract.query.filter_by(owner_id=from_user.id).all()
        for row in rows:
            row.owner_id = to_user.id
            row.owner_name = name
            # 同步部门：数据范围按部门过滤，只改人会导致接收人看不到
            row.dept_id = to_user.dept_id
        moved["contracts"] = len(rows)

    if "customers" in scopes:
        # D66 不变量：只有私有客户才有归属部门。这里必须显式过滤池状态与软删，
        # 否则历史上「public + owner」的脏行会被顺手改成新部门，把残留又造回来。
        # D46/R3-3：逐条写归属流水（与 flow.transfer 同口径）。
        rows = customer_rows
        for row in rows:
            old_dept_id = row.dept_id
            row.owner_id = to_user.id
            row.owner_name = name
            row.dept_id = to_user.dept_id
            # C1 / 施工单 0010：离职交接也是「改 dept_id 的地方」，板块同事务跟随，
            # 与 customer_transfer_service.transfer 完全同口径。
            sync_customer_segment(row)
            row.release_reason = None
            db.session.add(CustomerTransfer(
                customer_id=row.id,
                from_user_id=from_user.id,
                from_user_name=from_user.real_name,
                to_user_id=to_user.id,
                to_user_name=name,
                operator_id=getattr(actor, "id", None),
                operator_name=getattr(actor, "real_name", None),
                from_dept_id=old_dept_id,
                to_dept_id=to_user.dept_id,
                action="transfer",
                reason="WORKLOAD",
                note="人员交接（离职/转岗批量转交）",
                source="manual",
            ))
        moved["customers"] = len(rows)

    if "expiry" in scopes:
        rows = ExpiryItem.query.filter_by(owner_id=from_user.id).all()
        for row in rows:
            row.owner_id = to_user.id
            row.owner_name = name
            row.dept_id = to_user.dept_id
        moved["expiry"] = len(rows)

    if "followups" in scopes:
        rows = CustomerFollowup.query.filter_by(owner_id=from_user.id).all()
        for row in rows:
            row.owner_id = to_user.id
            row.owner_name = name
        moved["followups"] = len(rows)

    summary = "、".join(
        f"{SCOPE_LABELS[key]} {n} 条" for key, n in moved.items() if n
    ) or "无记录"
    write_log(
        "人员交接", "账号", f"{from_user.username} → {to_user.username}",
        f"{from_user.real_name} 名下转入 {to_user.real_name}：{summary}",
    )
    db.session.commit()
    return moved


# ---------------------------------------------------------------- 离职交接（W6-A）

def handover_stage_key(stage):
    """R6-2 排序辅助：阶段 → 排序键（未知阶段排最后）。"""
    return STAGE_ORDER.get((stage or "").strip(), 99)


def handover_candidates(leaving):
    """R6-2/R6-6：待交接清单——该员工名下私有客户，按价值（阶段）排序。

    每条返回结构含 ``customer`` / ``coowner_count`` / ``coowner_names``：
    接收人候选**优先展示其协办人**（R6-6），并标注该客户协办人数。
    """
    from services import customer_coowner_service as coowners

    rows = (
        Customer.query.filter(
            Customer.owner_id == leaving.id,
            Customer.pool_status == "private",
            Customer.is_deleted.is_(False),
        )
        .all()
    )
    result = []
    for customer in rows:
        active = coowners.list_coowners(customer)
        result.append({
            "customer": customer,
            "coowner_count": len(active),
            "coowner_names": [c.user.real_name for c in active if c.user],
        })
    # 阶段价值排序；同阶段按协办人数降序（协办多的更该优先指派熟人）
    result.sort(key=lambda item: (
        handover_stage_key(item["customer"].stage),
        -item["coowner_count"],
        item["customer"].customer_no or "",
    ))
    return result


def pending_customer_count(leaving):
    """批次内快照口径：名下私有、未软删客户数（R6-7 的「客户数」）。"""
    return Customer.query.filter(
        Customer.owner_id == leaving.id,
        Customer.pool_status == "private",
        Customer.is_deleted.is_(False),
    ).count()


def create_batch(leaving, actor, reason="", customer_count=None):
    """批次内生成交接快照（R6-7）：固化此刻的客户数，避免交接中被认领导致数字对不上。

    返回未 commit 的 :class:`HandoverBatch`；由调用方在完成逐条处理后
    ``finalize_batch`` 并提交（同一批次内快照与结果一致）。
    """
    batch = HandoverBatch(
        owner_id=leaving.id,
        owner_name=leaving.real_name,
        dept_id=leaving.dept_id,
        operator_id=getattr(actor, "id", None),
        operator_name=getattr(actor, "real_name", None),
        reason=reason or None,
        customer_count=(customer_count if customer_count is not None
                        else pending_customer_count(leaving)),
        status="draft",
    )
    db.session.add(batch)
    db.session.flush()
    return batch


def apply_batch_transfer(batch, leaving, to_user, actor, reason="离职批量移交",
                         customer_ids=None):
    """R6-3：批次内一键批量移交——逐条校验接收人、失败单列原因、成功即落库。"""
    from services import customer_transfer_service as flow

    try:
        outcome = flow.batch_transfer_detailed(
            leaving, to_user, actor=actor, reason=reason,
            customer_ids=customer_ids, note="离职批量移交")
    except ScopeViolationError:
        # 越权是批次级错误：连调用方已 flush 的交接批次快照一并回滚。
        db.session.rollback()
        raise

    for item in outcome.items:
        db.session.add(HandoverBatchItem(
            batch_id=batch.id,
            customer_id=item.customer_id,
            customer_no=item.customer_no,
            customer_name=item.customer_name,
            action=item.action if item.ok else "unhandled",
            result="ok" if item.ok else "failed",
            reason=item.reason or None,
            to_user_id=item.to_user_id,
            to_user_name=item.to_user_name,
        ))
    return outcome


def apply_batch_release(batch, leaving, actor, reason="", customer_ids=None, note=""):
    """R6-4：批次内一键批量释放——统一原因、逐条记录、逐条结果。"""
    from services import customer_transfer_service as flow

    try:
        outcome = flow.batch_release_detailed(
            leaving, actor=actor, reason=reason, customer_ids=customer_ids,
            note=note)
    except ScopeViolationError:
        db.session.rollback()
        raise

    for item in outcome.items:
        db.session.add(HandoverBatchItem(
            batch_id=batch.id,
            customer_id=item.customer_id,
            customer_no=item.customer_no,
            customer_name=item.customer_name,
            action=item.action if item.ok else "unhandled",
            result="ok" if item.ok else "failed",
            reason=item.reason or None,
            to_user_id=None,
            to_user_name=None,
        ))
    return outcome


def remove_all_coowners_for_user(user, actor, reason=""):
    """R6-5/D76：协办人离职——只解除协作并通知主负责人，归属不变、不写归属流水。

    直接复用 ``customer_coowner_service.remove_all_for_user``（不搬实现）。
    """
    from services import customer_coowner_service as coowners

    return coowners.remove_all_for_user(user, actor=actor, reason=reason)


def finalize_batch(batch, transferred=0, released=0):
    """按批次内结果回填计数（R6-7）：移交数 / 释放数 / 未处理数（= 客户数 - 成功）。"""
    batch.transferred_count = int(transferred)
    batch.released_count = int(released)
    handled = int(transferred) + int(released)
    batch.unhandled_count = max(0, int(batch.customer_count or 0) - handled)
    return batch


def confirm_batch(batch, actor):
    """部门经理确认归档（R6-7）：批次快照定稿，不再变动。"""
    if batch.status == "confirmed":
        return batch
    batch.status = "confirmed"
    batch.confirmed_by = getattr(actor, "id", None)
    batch.confirmed_at = datetime.now()
    write_log("交接清单归档", "离职交接批次", batch.id,
              f"{batch.owner_name or batch.owner_id}：客户 {batch.customer_count} / "
              f"移交 {batch.transferred_count} / 释放 {batch.released_count} / "
              f"未处理 {batch.unhandled_count}",
              operator=getattr(actor, "real_name", None))
    db.session.commit()
    return batch
