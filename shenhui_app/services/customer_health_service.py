"""客户进展与健康度：进展天数、停滞预警、健康度规则评分。

健康度是「规则算出来的」，AI 只把结果翻译成建议，不编造数据、不碰金额。

配置优先（AGENTS §2.7 / V1.3 §12.4 / D58）
------------------------------------------
健康度的**权重、阈值、分级边界**以及「近期跟进频次」统计窗口全部是配置项，
不在本文件、模板或注释里写死数字：

* ``health_rule_config`` 表（``models.HealthRuleConfig``）保存四维度及其参数，
  支持按部门覆盖全局默认值（``dept_id`` 为空 = 全局行）；
* 表里没有、或读库失败时，**唯一**的回退默认值在下面 ``DEFAULT_*`` 常量里，
  模板与设置页都从这里取（不各自复制一遍数字）；
* 改配置**无需改代码**，下一次调用即按新值评分。

四维度与默认权重（客户 2026-12-08 已确认的建议值 D8）：
``跟进频次 40 / 停滞天数 25 / 阶段 20 / 成交情况 15``，分级默认 80/60/40。
"""
from datetime import date, timedelta

from config import crm_followup_recent_days, crm_stale_days
from domain.customer import STAGE_DEAL, STAGE_DEFAULT, STAGE_INTENT
from extensions import db
from models import Customer, CustomerFollowup


# ---------------------------------------------------------------------------
# 维度定义与默认值（唯一来源）
#
# 维度顺序 = 设置页展示顺序，也 = 默认权重顺序（跟进频次→停滞天数→阶段→成交情况）。
# 这些常量是「表里查不到时的回退值」，模板/设置页一律从这里取，避免多处复制数字。
# ---------------------------------------------------------------------------
DIMENSIONS = ("followup_freq", "stale_days", "stage", "deal")
DIMENSION_LABELS = {
    "followup_freq": "跟进频次",
    "stale_days": "停滞天数",
    "stage": "阶段",
    "deal": "成交情况",
}
DIMENSION_HINTS = {
    "followup_freq": "近 N 天有效进展条数（N 见「健康度跟进频次窗口」），达到目标条数满分。",
    "stale_days": "距最近一次进展的天数：满分天数内满分，减半天数内线性减半，归零天数外计零。",
    "stage": "当前阶段与推进程度：成交满分、意向次之、线索较低，流失/停业/无效计零。",
    "deal": "成交距今天数在窗口内，或当前处于成交阶段 → 满分；否则计零。",
}

# 默认权重（客户确认：跟进频次 40 / 停滞天数 25 / 阶段 20 / 成交情况 15）
DEFAULT_WEIGHTS = {
    "followup_freq": 40.0,
    "stale_days": 25.0,
    "stage": 20.0,
    "deal": 15.0,
}
# 每维度一个主阈值：
#   followup_freq → 目标有效进展条数（达到即满分）
#   deal         → 成交时效窗口（天）
#   stale_days / stage 不直接使用主阈值（停滞用三段 level_boundary）
DEFAULT_THRESHOLDS = {
    "followup_freq": 4.0,
    "deal": 180.0,
}
# 停滞天数三段：满分天数 / 减半天数 / 归零天数（V1.3 §12.4 默认 7 / 30 / 60）
DEFAULT_STALE_BANDS = (7.0, 30.0, 60.0)
# 分级边界：健康 / 关注 / 预警；第四档「停滞」为最低档（V1.3 §12.4 默认 80 / 60 / 40）
DEFAULT_LEVELS = (80.0, 60.0, 40.0)

# ``level`` 维度行承载分级边界；其余维度行承载权重/阈值/停滞三段。
LEVEL_DIMENSION = "level"
LEVEL_LABELS = ("健康", "关注", "预警", "停滞")

# 阶段维度默认系数（占维度权重的比例）
STAGE_FACTORS = {
    STAGE_DEAL: 1.0,
    STAGE_INTENT: 0.7,
    STAGE_DEFAULT: 0.4,
}


def _parse_floats(text):
    """把 "80,60,40" 之类的逗号串解析成 float 列表；非法返回空列表。"""
    if text is None:
        return []
    out = []
    for token in str(text).replace("，", ",").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            out.append(float(token))
        except (TypeError, ValueError):
            return []
    return out


def _resolve_rows(dept_id):
    """取全局 +（可选）本部门的 health_rule_config 行，按维度去重（本部门优先）。"""
    from models import HealthRuleConfig

    try:
        query = HealthRuleConfig.query
        if dept_id is not None:
            query = query.filter(
                db.or_(HealthRuleConfig.dept_id == dept_id,
                       HealthRuleConfig.dept_id.is_(None)))
        else:
            query = query.filter(HealthRuleConfig.dept_id.is_(None))
        rows = query.all()
    except Exception:  # noqa: BLE001 —— 表未建/库不可用一律回退默认值
        return {}

    resolved = {}
    for row in rows:
        current = resolved.get(row.dimension)
        # 本部门行（dept_id 非空）优先于全局行
        if current is None or (row.dept_id is not None and current.dept_id is None):
            resolved[row.dimension] = row
    return resolved


def health_config(dept_id=None):
    """解析当前生效的健康度参数（本部门覆盖全局，缺省回退 DEFAULT_*）。

    返回 ``{"weights", "thresholds", "stale_bands", "levels"}``。只读，不写库。
    """
    resolved = _resolve_rows(dept_id)

    weights = dict(DEFAULT_WEIGHTS)
    thresholds = dict(DEFAULT_THRESHOLDS)
    stale_bands = DEFAULT_STALE_BANDS
    levels = DEFAULT_LEVELS

    for dim in DIMENSIONS:
        row = resolved.get(dim)
        if row is None:
            continue
        if row.weight is not None:
            weights[dim] = float(row.weight)
        if row.threshold is not None:
            thresholds[dim] = float(row.threshold)
        if dim == "stale_days":
            bands = _parse_floats(row.level_boundary)
            if len(bands) >= 3 and bands[0] < bands[1] < bands[2]:
                stale_bands = (bands[0], bands[1], bands[2])

    level_row = resolved.get(LEVEL_DIMENSION)
    if level_row is not None:
        parsed = _parse_floats(level_row.level_boundary)
        if len(parsed) >= 3 and parsed[0] > parsed[1] > parsed[2]:
            levels = (parsed[0], parsed[1], parsed[2])

    # 权重全零/负 → 视为脏配置，回退默认，避免评分恒为 0
    if sum(weights.values()) <= 0:
        weights = dict(DEFAULT_WEIGHTS)

    return {
        "weights": weights,
        "thresholds": thresholds,
        "stale_bands": stale_bands,
        "levels": levels,
    }


def snapshot():
    """设置页回显用：当前全局生效值 + 各维度标签/提示（模板不写数字）。

    ``weights``/``thresholds``/``stale_bands``/``levels`` 已解析为生效值（本部门
    覆盖合并后），并附带展示元数据，供 ``settings_crm.html`` 渲染。
    """
    cfg = health_config()
    return {
        "dimensions": [
            {"key": dim, "label": DIMENSION_LABELS[dim], "hint": DIMENSION_HINTS[dim]}
            for dim in DIMENSIONS
        ],
        "weights": cfg["weights"],
        "thresholds": cfg["thresholds"],
        "stale_bands": cfg["stale_bands"],
        "levels": cfg["levels"],
        "level_labels": LEVEL_LABELS,
        # 维度顺序与默认值（设置页占位符用）
        "default_weights": DEFAULT_WEIGHTS,
        "default_thresholds": DEFAULT_THRESHOLDS,
        "default_stale_bands": DEFAULT_STALE_BANDS,
        "default_levels": DEFAULT_LEVELS,
    }


def _num(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def save_health_config(values, updated_by=None):
    """把设置页提交的 ``health_*`` 键写入 ``health_rule_config``（全局行，dept_id=None）。

    ``values`` 形如 ``{"health_weight_deal": "15", ...}``；只处理出现且合法的键，
    缺省/非法值保持原有行不动。写库同时留痕（§12.4：记录变更人、时间与新值）。
    """
    from datetime import datetime as _dt

    from models import HealthRuleConfig
    from utils.audit import write_log

    now = _dt.now()

    def upsert(dimension, *, weight=None, threshold=None, boundary=None):
        row = HealthRuleConfig.query.filter(
            HealthRuleConfig.dept_id.is_(None),
            HealthRuleConfig.dimension == dimension,
        ).first()
        if row is None:
            row = HealthRuleConfig(
                dept_id=None, dimension=dimension, weight=0, created_at=now)
            db.session.add(row)
        if weight is not None:
            row.weight = weight
        if threshold is not None:
            row.threshold = threshold
        if boundary is not None:
            row.level_boundary = boundary
        row.updated_by = updated_by
        row.updated_at = now
        return row

    def take(key):
        if key not in values or values.get(key) is None:
            return None
        if str(values.get(key)).strip() == "":
            return None
        return _num(values.get(key))

    changed = []

    # 1. 四维度权重（允许 0～100，0 表示关闭该维度）
    weight_changes = {}
    for dim in DIMENSIONS:
        val = take(f"health_weight_{dim}")
        if val is not None and val >= 0:
            upsert(dim, weight=val)
            weight_changes[DIMENSION_LABELS[dim]] = val
    if weight_changes:
        changed.append("权重 " + "、".join(
            f"{k}={v:g}" for k, v in weight_changes.items()))

    # 2. 跟进频次目标条数 / 成交窗口
    target = take("health_followup_target")
    if target is not None and target > 0:
        upsert("followup_freq", threshold=target)
        changed.append(f"跟进频次目标={target:g}")
    deal_window = take("health_deal_window_days")
    if deal_window is not None and deal_window > 0:
        upsert("deal", threshold=deal_window)
        changed.append(f"成交窗口={deal_window:g}")

    # 3. 停滞天数三段（须单调递增：满分 < 减半 < 归零）
    band_vals = [take("health_stale_full_days"), take("health_stale_half_days"),
                 take("health_stale_zero_days")]
    if any(v is not None for v in band_vals):
        cur = health_config()["stale_bands"]
        merged = [v if v is not None else cur[i] for i, v in enumerate(band_vals)]
        if merged[0] < merged[1] < merged[2]:
            upsert("stale_days", boundary=",".join(f"{v:g}" for v in merged))
            changed.append("停滞三段=" + "/".join(f"{v:g}" for v in merged))

    # 4. 分级边界（健康 > 关注 > 预警）
    level_vals = [take("health_level_healthy"), take("health_level_attention"),
                  take("health_level_warning")]
    if any(v is not None for v in level_vals):
        cur = health_config()["levels"]
        merged = [v if v is not None else cur[i] for i, v in enumerate(level_vals)]
        if merged[0] > merged[1] > merged[2]:
            upsert(LEVEL_DIMENSION, boundary=",".join(f"{v:g}" for v in merged))
            changed.append("分级=" + "/".join(f"{v:g}" for v in merged))

    if changed:
        write_log("调整健康度参数", "客户健康度", None, "；".join(changed))
    return bool(changed)


# ---------------------------------------------------------------------------
# 进展时间
# ---------------------------------------------------------------------------

def last_followup_date(customer):
    """最近一次有效进展日期；优先用冗余列，缺失时从跟进记录实时算。"""
    if getattr(customer, "last_followup_date", None):
        return customer.last_followup_date
    rows = CustomerFollowup.query.filter_by(
        customer_id=customer.id, status="active"
    ).all()
    dates = [r.follow_date for r in rows if r.follow_date]
    return max(dates) if dates else None


def days_since_followup(customer, today=None):
    """距最近进展天数；从未有进展时返回 None（调用方按建档日另行处理）。"""
    today = today or date.today()
    last = last_followup_date(customer)
    if not last:
        return None
    return (today - last).days


def is_stale(customer, today=None):
    """是否进展停滞（超过阈值天数）。无进展记录按建档日算。"""
    today = today or date.today()
    days = days_since_followup(customer, today)
    if days is None:
        base = customer.created_at.date() if customer.created_at else today
        days = (today - base).days
    return days > crm_stale_days()


def refresh_last_followup(customer):
    """兼容包装（D71）：委托给 ``customer_service.refresh_last_followup_times``。

    该列（``last_followup_at``）的**唯一维护入口**是
    ``services.customer_service.refresh_last_followup_times``（新增/更正/作废进展
    三处调用点）。本函数原先只写旧列 ``last_followup_date``，与 §5.7「以进展记录
    最大时间为准」不一致；W5a 起已无调用方，保留原名只为不破坏潜在旧调用方，
    逻辑一律委托过去（改一处即可，不复制第二份口径）。
    """
    from services import customer_service

    return customer_service.refresh_last_followup_times(customer)


def stale_board(user):
    """进展看板：当前用户可见客户中，按停滞天数倒序返回。

    返回 [(customer, days, last_date, latest_note), ...]
    """
    from utils.customer_scope import visible_customer_query

    query = visible_customer_query(user)
    today = date.today()
    result = []
    for customer in query.all():
        days = days_since_followup(customer, today)
        if days is None:
            base = customer.created_at.date() if customer.created_at else today
            days = (today - base).days
        if days <= crm_stale_days():
            continue
        last = last_followup_date(customer)
        latest = CustomerFollowup.query.filter_by(
            customer_id=customer.id, status="active"
        ).order_by(CustomerFollowup.follow_date.desc()).first()
        result.append((customer, days, last, latest.content if latest else ""))
    result.sort(key=lambda row: row[1], reverse=True)
    return result


# ---------------------------------------------------------------------------
# 健康度评分（全部读配置）
# ---------------------------------------------------------------------------

def _freshness_score(days, weight, bands):
    """停滞天数维度：满分天数内满分 → 减半天数内线性减半 → 归零天数外计零。"""
    full_d, half_d, zero_d = bands
    if days <= full_d:
        return float(weight)
    if days <= half_d:
        span = (half_d - full_d) or 1
        return weight * (1.0 - 0.5 * (days - full_d) / span)
    if days <= zero_d:
        span = (zero_d - half_d) or 1
        return (weight / 2.0) * (1.0 - (days - half_d) / span)
    return 0.0


def _level_of(score, levels):
    healthy, attention, warning = levels
    if score >= healthy:
        return LEVEL_LABELS[0]
    if score >= attention:
        return LEVEL_LABELS[1]
    if score >= warning:
        return LEVEL_LABELS[2]
    return LEVEL_LABELS[3]


def health_score(customer, today=None, config=None):
    """健康度评分（0-100）与等级：健康/关注/预警/停滞。

    四维度加权，权重、阈值、分级边界全部来自 ``health_rule_config``（缺省回退
    ``DEFAULT_*``）。改动配置后**无需改代码**，下一次调用即生效。
    """
    today = today or date.today()
    cfg = config or health_config(getattr(customer, "dept_id", None))
    weights = cfg["weights"]

    # 1. 跟进频次：近 N 天（N=crm_followup_recent_days）有效进展条数 / 目标条数
    window = crm_followup_recent_days()
    recent = CustomerFollowup.query.filter(
        CustomerFollowup.customer_id == customer.id,
        CustomerFollowup.status == "active",
        CustomerFollowup.follow_date >= today - timedelta(days=window),
    ).count()
    target = cfg["thresholds"].get("followup_freq") or DEFAULT_THRESHOLDS["followup_freq"]
    freq = weights["followup_freq"] * min(1.0, recent / target) if target > 0 else 0.0

    # 2. 停滞天数
    days = days_since_followup(customer, today)
    if days is None:
        base = customer.created_at.date() if customer.created_at else today
        days = (today - base).days
    fresh = _freshness_score(days, weights["stale_days"], cfg["stale_bands"])

    # 3. 阶段
    stage = weights["stage"] * STAGE_FACTORS.get(
        (getattr(customer, "stage", None) or "").strip(), 0.0)

    # 4. 成交情况：成交阶段，或距最近成交在窗口内 → 满分
    deal_window = cfg["thresholds"].get("deal") or DEFAULT_THRESHOLDS["deal"]
    last_deal = getattr(customer, "last_deal_date", None)
    if (getattr(customer, "stage", None) or "").strip() == STAGE_DEAL or (
            last_deal and (today - last_deal).days <= deal_window):
        deal = weights["deal"]
    else:
        deal = 0.0

    score = int(round(min(100.0, max(0.0, freq + fresh + stage + deal))))
    return score, _level_of(score, cfg["levels"])


def advice(customer, today=None):
    """基于规则结果生成维护建议（人话），不编造数据。"""
    score, level = health_score(customer, today)
    days = days_since_followup(customer, today)
    if days is None:
        today = today or date.today()
        base = customer.created_at.date() if customer.created_at else today
        days = (today - base).days
    if level == LEVEL_LABELS[3]:
        text = f"已 {days} 天无进展，建议本周电话回访并补录进展，或考虑移交/释放。"
    elif level == LEVEL_LABELS[2]:
        text = f"已 {days} 天无进展，建议安排一次拜访并更新跟进记录。"
    elif level == LEVEL_LABELS[1]:
        text = f"最近进展在 {days} 天前，建议跟进一次以维持热度。"
    else:
        text = "客户维护状态良好，保持现有跟进节奏。"
    return {"score": score, "level": level, "days": days, "advice": text}
