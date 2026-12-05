"""客户域规则：纯 Python，无数据库/HTTP 依赖。

- 客户分级：等级合法性、默认等级
- 联系人主次判断：设置主联系人时其他人必须降为次
- 跟进逾期判断：下次跟进日与今天的关系
- 编号生成：给定已有编号集合 → 下一个编号（规则集中在此，查询由 repo 提供）
"""
from datetime import date, datetime, timedelta


CUSTOMER_LEVELS = ("A", "B", "C")
CUSTOMER_STATUS_DEFAULT = "合作中"

# ---------------------------------------------------------------------------
# V1.3 §4.4 客户阶段六值与阶段状态机（R1-5 / R1-6 / R1-13 / R1-14、§4.5）
#
# 纯领域规则：不触库、不触 HTTP。阶段字段的唯一权威枚举在这里集中定义，
# services/customer_service.py 只做 re-export（旧调用方仍可用 svc.CUSTOMER_STAGES）。
# ---------------------------------------------------------------------------

# 「线性线索→意向→成交」是正向推进；流失/停业/无效是终止态。
CUSTOMER_STAGES = ("线索", "意向", "成交", "流失", "停业", "无效")
STAGE_DEFAULT = "线索"
STAGE_INTENT = "意向"
STAGE_DEAL = "成交"
STAGE_LOST = "流失"
STAGE_CLOSED = "停业"
STAGE_INVALID = "无效"

# R1-13：停业「恢复活跃」= 回到下面任一活跃阶段，须部门经理确认。
ACTIVE_STAGES = (STAGE_DEFAULT, STAGE_INTENT, STAGE_DEAL)

# R5-4：填写这些「已…」类进展时，提示是否升级为意向阶段（由填写人确认）。
UPGRADE_KEYWORDS = ("已洽谈", "已报价", "已打样")

# ---------------------------------------------------------------------------
# V1.3 表 4-3 阶段默认停留期限（决定「回收候选」与「阶段超期」）
#
#   线索 90 天 ｜ 意向 180 天 ｜ 成交「复购周期 180 天」
#
# 三个值都是**配置项**（R1-12 / AGENTS §2.7 配置优先），默认值集中在这里，
# 读取入口是 ``config.crm_stage_deadline_days(stage)``；本模块保持纯领域：
# 不读 settings、不触库、不触 HTTP，只按传入的 ``deadline_days`` 算数。
#
# 期限起算点（表 5-3 触发条件原文）：
#   * 线索 / 意向：「距**最后一次进展**达到期限仍无成交」→ 起算点 = last_followup_at；
#   * 成交：「距**最近一次成交**超过复购周期」        → 起算点 = last_deal_date。
# 起算点缺失时回退到建档时间（created_at），保证新档案也有期限口径。
# ---------------------------------------------------------------------------

# 阶段 → 系统设置键（设置页可维护，见 blueprints/settings.py 的 CRM 段）
STAGE_DEADLINE_SETTING_KEYS = {
    STAGE_DEFAULT: "crm_stage_lead_days",
    STAGE_INTENT: "crm_stage_intent_days",
    STAGE_DEAL: "crm_stage_deal_days",
}

# 阶段 → 基线默认期限（天），逐字取自表 4-3
STAGE_DEADLINE_DEFAULTS = {
    STAGE_DEFAULT: 90,
    STAGE_INTENT: 180,
    STAGE_DEAL: 180,
}

# 有期限的阶段（表 4-3 里「—」的流失/停业/无效不参与回收候选与超期判定）
DEADLINE_STAGES = (STAGE_DEFAULT, STAGE_INTENT, STAGE_DEAL)

# 表 4-3「到期动作」原文，供页面展示同一口径（不在模板里复制文案）
STAGE_DEADLINE_ACTIONS = {
    STAGE_DEFAULT: "提醒补充进展；仍无有效证据时提示判定为无效客户",
    STAGE_INTENT: "进入回收候选，由部门经理复核",
    STAGE_DEAL: "超期无新成交进入回收候选，须选择未继续成交原因",
}

# 回收候选触发类型（写入 customer_recycle_candidates.trigger_type）
TRIGGER_LEAD_OVERDUE = "LEAD_OVERDUE"
TRIGGER_INTENT_OVERDUE = "INTENT_OVERDUE"
TRIGGER_DEAL_REPURCHASE = "DEAL_REPURCHASE_OVERDUE"

RECYCLE_TRIGGER_LABELS = {
    TRIGGER_LEAD_OVERDUE: "线索超期",
    TRIGGER_INTENT_OVERDUE: "意向超期",
    TRIGGER_DEAL_REPURCHASE: "成交后无新成交超复购周期",
}

# 复核结论（写入 customer_recycle_candidates.review_result）——§5.4 三选一
REVIEW_PENDING = "pending"
REVIEW_RELEASED = "released"
REVIEW_EXTENDED = "extended"
REVIEW_REASSIGNED = "reassigned"

RECYCLE_DECISIONS = (REVIEW_RELEASED, REVIEW_EXTENDED, REVIEW_REASSIGNED)

REVIEW_RESULT_LABELS = {
    REVIEW_PENDING: "待复核",
    REVIEW_RELEASED: "释放回公共池",
    REVIEW_EXTENDED: "延长跟进",
    REVIEW_REASSIGNED: "改派他人",
}


def normalize_stage(value, default=STAGE_DEFAULT):
    """阶段收敛到六值：空值取默认；非法值返回 None，由调用方决定拒绝/留空。"""
    text = (value or "").strip()
    if not text:
        return default
    return text if text in CUSTOMER_STAGES else None


def stage_requires_deal_evidence(to_stage) -> bool:
    """R1-6：标记成交必须同时填成交日期与判定依据。"""
    return (to_stage or "").strip() == STAGE_DEAL


def stage_requires_manager_confirm(from_stage, to_stage) -> bool:
    """R1-13：回退须部门经理确认 —— 成交→意向、停业→活跃（线索/意向/成交）。"""
    src = (from_stage or "").strip()
    dst = (to_stage or "").strip()
    if src == STAGE_DEAL and dst == STAGE_INTENT:
        return True
    if src == STAGE_CLOSED and dst in ACTIVE_STAGES:
        return True
    return False


def stage_requires_reason(from_stage, to_stage) -> bool:
    """R1-13：线索（或任意阶段）直接判无效必须填原因。

    对「无效」取**超集**口径：任何阶段 → 无效都要求原因（原文只点名「线索直接
    判无效」，把成交/意向判无效同样是有后果的处置，缺原因不可追溯）。
    """
    return (to_stage or "").strip() == STAGE_INVALID


def has_upgrade_signal(content) -> bool:
    """R5-4：进展内容是否命中「已洽谈/已报价/已打样」类升级信号。"""
    text = content or ""
    return any(word in text for word in UPGRADE_KEYWORDS)


# ---------------------------------------------------------------------------
# 表 4-3 阶段期限：剩余天数 / 是否超期（纯函数，回收候选与看板共用）
# ---------------------------------------------------------------------------

def _as_datetime(value):
    """把 date / datetime / None 统一成 datetime（None 原样返回）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    return None


def stage_deadline_base(stage, *, last_followup_at=None, last_deal_date=None,
                        created_at=None):
    """期限起算点（表 5-3 触发口径）：成交看最近成交，其余看最近进展。

    起算点缺失时依次回退：成交 → last_deal_date → created_at；
    线索/意向 → last_followup_at → created_at。都没有则返回 ``None``
    （调用方按"无期限口径"处理，不凭空造一个起算点）。
    """
    text = (stage or "").strip()
    if text == STAGE_DEAL:
        return _as_datetime(last_deal_date) or _as_datetime(created_at)
    if text in (STAGE_DEFAULT, STAGE_INTENT):
        return _as_datetime(last_followup_at) or _as_datetime(created_at)
    return None


def recycle_trigger_type(stage):
    """阶段 → 回收候选触发类型编码；无期限阶段返回 None。"""
    return {
        STAGE_DEFAULT: TRIGGER_LEAD_OVERDUE,
        STAGE_INTENT: TRIGGER_INTENT_OVERDUE,
        STAGE_DEAL: TRIGGER_DEAL_REPURCHASE,
    }.get((stage or "").strip())


def stage_deadline_status(stage, deadline_days, *, last_followup_at=None,
                          last_deal_date=None, created_at=None, today=None):
    """算一个客户的阶段期限状态（回收候选与看板的**唯一**口径）。

    返回字典：
        ``stage``          阶段原文
        ``has_deadline``   该阶段是否在表 4-3 的期限表内（且配置了正数期限）
        ``base``           起算点 datetime（缺失为 None，此时不判超期）
        ``deadline``       起算点 + 期限天数的 datetime
        ``remaining_days`` 剩余天数（已超期为负数）
        ``overdue``        是否超期（``remaining_days < 0``）
        ``trigger_type``   回收候选触发编码（仅超期时有值）
        ``action``         表 4-3「到期动作」原文
    """
    text = (stage or "").strip()
    result = {
        "stage": text,
        "has_deadline": False,
        "base": None,
        "deadline": None,
        "remaining_days": None,
        "overdue": False,
        "trigger_type": None,
        "action": STAGE_DEADLINE_ACTIONS.get(text),
    }
    if text not in DEADLINE_STAGES:
        return result
    try:
        days = int(deadline_days)
    except (TypeError, ValueError):
        return result
    if days <= 0:
        return result

    base = stage_deadline_base(
        text, last_followup_at=last_followup_at,
        last_deal_date=last_deal_date, created_at=created_at)
    result["has_deadline"] = True
    if base is None:
        return result

    deadline = base + timedelta(days=days)
    today = today or date.today()
    now = _as_datetime(today) or datetime.now()
    remaining = (deadline.date() - now.date()).days
    result.update(
        base=base,
        deadline=deadline,
        remaining_days=remaining,
        overdue=remaining < 0,
        trigger_type=recycle_trigger_type(text) if remaining < 0 else None,
    )
    return result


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
    """跟进记录按日期倒序，缺日期排最后；同一天用 created_at 再排（更正链稳定）。"""
    return sorted(
        followups,
        key=lambda f: (f.follow_date or date.min,
                       getattr(f, "created_at", None) or datetime.min),
        reverse=True,
    )


# 跟进记录可见状态：已软删除的记录不再出现在详情页与导出里
FOLLOWUP_ACTIVE = "active"
FOLLOWUP_DELETED = "deleted"


def active_followups(followups):
    return [f for f in followups if (getattr(f, "status", None) or FOLLOWUP_ACTIVE) == FOLLOWUP_ACTIVE]


def can_modify_followup(followup, customer, actor, *, is_super=False,
                        is_dept_admin=False, same_dept=False):
    """跟进记录的删改权限：记录本人 / 客户责任人 / 本部门经理 / 超管。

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
