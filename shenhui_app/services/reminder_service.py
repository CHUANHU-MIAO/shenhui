"""提醒应用服务：收集命中项、判定窗口、防重复、按收件人分组。

从 jobs/reminder_job.py 拆出（阶段 4）：纯业务编排，邮件发送仍由 job 负责。
"""
from datetime import date

from config import module_enabled
from models import Contract, ExpiryItem, ReminderLog, User, get_setting
from domain import expiry as expiry_rules


def load_reminder_config():
    enabled = str(get_setting("remind_enabled", "1")) == "1"
    try:
        w1 = int(get_setting("remind_w1", "10"))
        w2 = int(get_setting("remind_w2", "3"))
    except (TypeError, ValueError):
        w1, w2 = 10, 3
    return enabled, w1, w2, get_setting("mail_mode", "owner")


def collect_hits(today=None, w1=10, w2=3):
    """收集进入提醒窗口的合同与时效文件（不写库、不发邮件）。

    交付模块开关（``SHENHUI_OFF_MODULES``）同样约束本作业：合同/时效模块被关掉时，
    对应业务即使库里还有历史数据，也不得再生成提醒或发邮件（D107）。两模块都关时
    直接返回空列表，调用方据此跳过整次作业。
    """
    today = today or date.today()
    items = []
    if module_enabled("contract"):
        contracts = Contract.query.filter(
            Contract.status.in_(["pending", "active"]),
            Contract.end_date.isnot(None),
        ).all()
        for c in contracts:
            window = expiry_rules.window_for((c.end_date - today).days, w1, w2)
            if window:
                items.append({
                    "biz_type": "contract", "biz_id": c.id, "window": window,
                    "title": c.name,
                    "detail": f"{c.contract_no} · 到期 {c.end_date} · {c.display_status}",
                    "owner": c,
                })
    if module_enabled("expiry"):
        expiries = ExpiryItem.query.filter(
            ExpiryItem.status != "已作废",
            ExpiryItem.expiry_date.isnot(None),
        ).all()
        for e in expiries:
            window = expiry_rules.window_for((e.expiry_date - today).days, w1, w2)
            if window:
                items.append({
                    "biz_type": "expiry", "biz_id": e.id, "window": window,
                    "title": e.name,
                    "detail": f"{e.item_no} · 有效期至 {e.expiry_date} · {e.category}",
                    "owner": e,
                })
    return items


def dedupe_today(items, today=None):
    """同日同记录同窗口只提醒一次：返回 (fresh, skipped)。"""
    today = today or date.today()
    fresh, skipped = [], 0
    for item in items:
        exists = ReminderLog.query.filter_by(
            biz_type=item["biz_type"], biz_id=item["biz_id"],
            window=item["window"], send_date=today,
        ).first()
        if exists:
            skipped += 1
        else:
            fresh.append(item)
    return fresh, skipped


def recipients_for(item, mail_mode):
    if mail_mode == "summary":
        return [u.email for u in User.query.filter_by(status="启用").all() if u.email]
    owner = item["owner"]
    uid = getattr(owner, "owner_id", None)
    from extensions import db
    user = db.session.get(User, uid) if uid else None
    return [user.email] if user and user.email and user.status == "启用" else []


def group_by_recipient(fresh, mail_mode):
    """返回 {email: [item, ...]}，并给每个 item 回填 recipients。"""
    by_recipient = {}
    for item in fresh:
        recipients = recipients_for(item, mail_mode)
        item["recipients"] = recipients
        for email in recipients:
            by_recipient.setdefault(email, []).append(item)
    return by_recipient


def build_mail_body(group, today=None):
    today = today or date.today()
    lines = [f"{i['window']} | {i['title']} | {i['detail']}" for i in group]
    return (
        f"{get_setting('unit_name', '申辉精化')} 到期提醒\n\n"
        f"以下 {len(group)} 项进入提醒窗口，请及时处理：\n\n"
        + "\n".join(lines)
        + "\n\n本邮件由综合业务管理平台自动发送。"
    )


def write_reminder_logs(fresh, today=None):
    from extensions import db
    today = today or date.today()
    for item in fresh:
        recipients = ",".join(item.get("recipients", [])) or "无邮箱"
        db.session.add(ReminderLog(
            biz_type=item["biz_type"], biz_id=item["biz_id"],
            window=item["window"],
            channel="mail" if item.get("recipients") else "none",
            recipients=recipients, send_date=today,
            result="成功" if item.get("recipients") else "无邮箱",
        ))
