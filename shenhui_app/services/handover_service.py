"""人员交接：离职 / 转岗时把名下业务整批转给他人。

为什么单独做：
- 现在删账号只把 owner_id 置空，记录变"无主"——非超管只能靠部门范围看到，
  首页待办、到期提醒、责任人字段全部失效；
- 逐条进编辑页改负责人，几十条就不现实。
本模块把"合同 / 客户 / 时效文件 / 跟进记录"一次性转交，并写操作日志留痕。
"""
from extensions import db
from models import Contract, Customer, CustomerFollowup, ExpiryItem
from utils.audit import write_log

# (key, 名称, 说明) —— 顺序即页面展示顺序
SCOPES = [
    ("contracts", "合同", "改合同负责人与归属部门"),
    ("customers", "客户", "改客户责任人与归属部门"),
    ("expiry", "时效文件", "改时效文件责任人与保管部门"),
    ("followups", "跟进记录", "改跟进记录录入人（不涉及部门）"),
]
SCOPE_LABELS = {key: label for key, label, _ in SCOPES}
SCOPE_KEYS = [key for key, _label, _ in SCOPES]


def counts(user_id):
    """离任人名下各类记录数量（用于交接前预览，也用删账号前的拦截）。"""
    if not user_id:
        return {key: 0 for key in SCOPE_KEYS}
    return {
        "contracts": Contract.query.filter_by(owner_id=user_id).count(),
        "customers": Customer.query.filter_by(owner_id=user_id).count(),
        "expiry": ExpiryItem.query.filter_by(owner_id=user_id).count(),
        "followups": CustomerFollowup.query.filter_by(owner_id=user_id).count(),
    }


def pending_total(user_id):
    return sum(counts(user_id).values())


def apply(from_user, to_user, scopes, actor):
    """批量转交。返回 {key: 转交条数}。调用方负责事务边界内的校验。"""
    scopes = [s for s in scopes if s in SCOPE_KEYS]
    name = to_user.real_name
    moved = {key: 0 for key in scopes}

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
        # 逐条流水（R3-3/AGENTS §2.6）仍属 W6 的离职批量移交改造（D75），本处不加。
        rows = Customer.query.filter(
            Customer.owner_id == from_user.id,
            Customer.pool_status == "private",
            Customer.is_deleted.is_(False),
        ).all()
        for row in rows:
            row.owner_id = to_user.id
            row.owner_name = name
            row.dept_id = to_user.dept_id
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
