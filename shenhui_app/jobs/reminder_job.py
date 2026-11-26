"""到期提醒作业：T-10 / T-3 两级预警 + 邮件送达 + 防重复日志。

由 Windows 计划任务每日调用：python -m jobs.reminder_job
"""
import os
import smtplib
import sys
from datetime import date
from email.message import EmailMessage

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Contract, ExpiryItem, ReminderLog, User, get_setting, set_setting,
)
from utils.audit import write_log  # noqa: E402


def send_mail(subject, body, recipient):
    host = (get_setting("smtp_host", "") or "").strip()
    recipient = (recipient or "").strip()
    if not host or not recipient:
        return False, "未配置 SMTP 或收件人"
    port = int(get_setting("smtp_port", "25") or 25)
    user = (get_setting("smtp_user", "") or "").strip()
    password = get_setting("smtp_password", "") or ""
    use_tls = str(get_setting("smtp_use_tls", "0")) == "1"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user or "shenhui@local"
    msg["To"] = recipient
    msg.set_content(body)
    try:
        with smtplib.SMTP(host, port, timeout=10) as server:
            if use_tls:
                server.starttls()
            if user:
                server.login(user, password)
            server.send_message(msg)
        return True, "发送成功"
    except Exception as exc:
        return False, f"发送失败：{exc}"


def _window_for(days, w1, w2):
    if days is None:
        return None
    if days < 0:
        return "已过期"
    if days <= w2:
        return "T-3"
    if days <= w1:
        return "T-10"
    return None


def _recipients_for(item, mail_mode):
    if mail_mode == "summary":
        return [
            u.email for u in User.query.filter_by(status="启用").all()
            if u.email
        ]
    owner = db.session.get(User, item.owner_id) if getattr(item, "owner_id", None) else None
    return [owner.email] if owner and owner.email and owner.status == "启用" else []


def run():
    app = create_app()
    with app.app_context():
        if str(get_setting("remind_enabled", "1")) != "1":
            return {"enabled": False, "message": "提醒未启用"}
        try:
            w1 = int(get_setting("remind_w1", "10"))
            w2 = int(get_setting("remind_w2", "3"))
        except (TypeError, ValueError):
            w1, w2 = 10, 3
        mail_mode = get_setting("mail_mode", "owner")
        today = date.today()

        items = []
        contracts = Contract.query.filter(
            Contract.status.in_(["pending", "active"]),
            Contract.end_date.isnot(None),
        ).all()
        for c in contracts:
            window = _window_for((c.end_date - today).days, w1, w2)
            if window:
                items.append(
                    {
                        "biz_type": "contract",
                        "biz_id": c.id,
                        "window": window,
                        "title": c.name,
                        "detail": f"{c.contract_no} · 到期 {c.end_date} · {c.display_status}",
                        "owner": c,
                    }
                )

        expiries = ExpiryItem.query.filter(
            ExpiryItem.status != "已作废",
            ExpiryItem.expiry_date.isnot(None),
        ).all()
        for e in expiries:
            window = _window_for((e.expiry_date - today).days, w1, w2)
            if window:
                items.append(
                    {
                        "biz_type": "expiry",
                        "biz_id": e.id,
                        "window": window,
                        "title": e.name,
                        "detail": f"{e.item_no} · 有效期至 {e.expiry_date} · {e.category}",
                        "owner": e,
                    }
                )

        # 同日同记录同窗口只提醒一次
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

        by_recipient = {}
        for item in fresh:
            recipients = _recipients_for(item["owner"], mail_mode)
            item["recipients"] = recipients
            if recipients:
                for email in recipients:
                    by_recipient.setdefault(email, []).append(item)

        sent, failed = 0, 0
        for email, group in by_recipient.items():
            lines = [
                f"{i['window']} | {i['title']} | {i['detail']}" for i in group
            ]
            body = (
                f"{get_setting('unit_name', '金方砖')} 到期提醒\n\n"
                f"以下 {len(group)} 项进入提醒窗口，请及时处理：\n\n"
                + "\n".join(lines)
                + "\n\n本邮件由综合业务管理平台自动发送。"
            )
            ok, message = send_mail(f"到期提醒（{today:%Y-%m-%d}）", body, email)
            if ok:
                sent += 1
            else:
                failed += 1

        for item in fresh:
            recipients = ",".join(item["recipients"]) or "无邮箱"
            log = ReminderLog(
                biz_type=item["biz_type"],
                biz_id=item["biz_id"],
                window=item["window"],
                channel="mail" if item["recipients"] else "none",
                recipients=recipients,
                send_date=today,
                result="成功" if item["recipients"] else "无邮箱",
            )
            db.session.add(log)
        write_log(
            "发送提醒", "提醒", today.isoformat(),
            f"命中 {len(items)} 条 / 新发 {len(fresh)} 条 / 跳过 {skipped} 条 / 邮件 {sent} 封，失败 {failed} 封",
        )
        set_setting("last_remind_at", today.isoformat())
        db.session.commit()
        return {
            "hits": len(items), "new": len(fresh), "skipped": skipped,
            "mails": sent, "failed": failed,
        }


if __name__ == "__main__":
    print(run())
