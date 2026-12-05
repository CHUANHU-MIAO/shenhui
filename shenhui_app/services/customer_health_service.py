"""客户进展与健康度：进展天数、停滞预警（R5-3 默认 30 天，可配置）、健康度规则评分。

健康度是「规则算出来的」，AI 只把结果翻译成建议，不编造数据、不碰金额。
所有天数口径（停滞阈值、跟进频次窗口）都来自 ``config`` 的配置项，
页面与模板不得写死数字（AGENTS §2.7 配置优先）。
"""
from datetime import date, timedelta

from config import crm_followup_recent_days, crm_stale_days
from models import Customer, CustomerFollowup
from utils.customer_scope import visible_customer_query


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


def health_score(customer, today=None):
    """健康度评分（0-100）与等级：健康/关注/预警/停滞。

    维度：进展新鲜度 40% + 跟进频次 25% + 阶段推进 20% + 资料完整 15%。
    """
    today = today or date.today()
    threshold = crm_stale_days()

    # 1. 进展新鲜度（40）
    days = days_since_followup(customer, today)
    if days is None:
        base = customer.created_at.date() if customer.created_at else today
        days = (today - base).days
    if days <= threshold / 3:
        fresh = 40
    elif days <= threshold * 2 / 3:
        fresh = 28
    elif days <= threshold:
        fresh = 16
    else:
        fresh = 4

    # 2. 跟进频次（25）：近 N 天进展条数（D58：窗口从硬编码 90 改为配置项）
    window = crm_followup_recent_days()
    recent = CustomerFollowup.query.filter(
        CustomerFollowup.customer_id == customer.id,
        CustomerFollowup.status == "active",
        CustomerFollowup.follow_date >= today - timedelta(days=window),
    ).count()
    freq = min(25, recent * 6)

    # 3. 阶段推进（20）：按状态粗判
    stage_map = {"已签订合同": 20, "合同签署": 20, "洽谈中": 14, "已回访": 12, "潜在客户": 6}
    stage = 0
    for key, score in stage_map.items():
        if key in (customer.status or ""):
            stage = score
            break
    if not stage:
        stage = 10

    # 4. 资料完整度（15）
    complete = 0
    for field in ("region", "address", "industry", "credit_code"):
        if getattr(customer, field, None):
            complete += 3
    if customer.contacts:
        complete += 3
    complete = min(15, complete)

    score = fresh + freq + stage + complete
    if score >= 80:
        level = "健康"
    elif score >= 60:
        level = "关注"
    elif score >= 40:
        level = "预警"
    else:
        level = "停滞"
    return score, level


def advice(customer, today=None):
    """基于规则结果生成维护建议（人话），不编造数据。"""
    score, level = health_score(customer, today)
    days = days_since_followup(customer, today)
    if days is None:
        today = today or date.today()
        base = customer.created_at.date() if customer.created_at else today
        days = (today - base).days
    if level == "停滞":
        text = f"已 {days} 天无进展，建议本周电话回访并补录进展，或考虑移交/释放。"
    elif level == "预警":
        text = f"已 {days} 天无进展，建议安排一次拜访并更新跟进记录。"
    elif level == "关注":
        text = f"最近进展在 {days} 天前，建议跟进一次以维持热度。"
    else:
        text = "客户维护状态良好，保持现有跟进节奏。"
    return {"score": score, "level": level, "days": days, "advice": text}
