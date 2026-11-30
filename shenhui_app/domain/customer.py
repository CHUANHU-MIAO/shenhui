"""客户域规则：纯 Python，无数据库/HTTP 依赖。

- 客户分级：等级合法性、默认等级
- 联系人主次判断：设置主联系人时其他人必须降为次
- 跟进逾期判断：下次跟进日与今天的关系
- 编号生成：给定已有编号集合 → 下一个编号（规则集中在此，查询由 repo 提供）
"""
from datetime import date


CUSTOMER_LEVELS = ("A", "B", "C")
CUSTOMER_STATUS_DEFAULT = "合作中"


def normalize_level(level, default="B"):
    """非法等级归一到默认值，避免脏值进库。"""
    value = (level or "").strip().upper()
    return value if value in CUSTOMER_LEVELS else default


def default_status(status):
    return (status or "").strip() or CUSTOMER_STATUS_DEFAULT


def next_customer_no(existing_numbers, today=None):
    """给定同前缀编号集合，生成下一个 KH-年-0001 格式编号。

    existing_numbers: 可迭代的编号字符串（已由 repo 按前缀查出）
    """
    today = today or date.today()
    prefix = f"KH-{today.year}-"
    nums = []
    for no in existing_numbers:
        if no and no.startswith(prefix):
            tail = no[len(prefix):]
            if tail.isdigit():
                nums.append(int(tail))
    return f"{prefix}{max(nums) + 1 if nums else 1:04d}"


def new_primary_contact(contacts, target_id):
    """主联系人切换规则：返回 [(联系人, 是否为主), ...] 中需要改动的项。

    contacts: 该客户现有联系人对象（含 id/is_primary）
    target_id: 本次要设为主的联系人 id
    只有"原来为主且不是本次目标"的联系人需要降级。
    """
    changes = []
    for c in contacts:
        if c.is_primary and c.id != target_id:
            changes.append((c, False))
    return changes


def followup_overdue(next_date, today=None):
    """下次跟进日是否已逾期（含当天到期前不算逾期）。"""
    if not next_date:
        return False
    today = today or date.today()
    return next_date < today


def sort_followups(followups):
    """跟进记录按日期倒序，缺日期排最后。"""
    return sorted(
        followups,
        key=lambda f: (f.follow_date or date.min),
        reverse=True,
    )


# 跟进记录可见状态：已软删除的记录不再出现在详情页与导出里
FOLLOWUP_ACTIVE = "active"
FOLLOWUP_DELETED = "deleted"


def active_followups(followups):
    return [f for f in followups if (getattr(f, "status", None) or FOLLOWUP_ACTIVE) == FOLLOWUP_ACTIVE]


def can_modify_followup(followup, customer, actor, *, is_super=False,
                        is_dept_admin=False, same_dept=False):
    """跟进记录的删改权限：记录本人 / 客户责任人 / 本部门管理员 / 超管。

    以前"有 customer:edit 就能删任何人的跟进"，客户要求收口到上面这四类人。
    """
    if is_super:
        return True
    actor_id = getattr(actor, "id", None)
    if actor_id and getattr(followup, "owner_id", None) == actor_id:
        return True
    if actor_id and getattr(customer, "owner_id", None) == actor_id:
        return True
    return bool(is_dept_admin and same_dept)
