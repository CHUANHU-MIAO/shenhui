"""到期提醒作业：编排服务层 + 邮件发送。每日由计划任务调用。

业务规则（窗口、分组、防重复）已在 services/reminder_service.py 与 domain/expiry.py，
本文件只负责"发邮件"这一 I/O 边界。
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
from models import get_setting, set_setting  # noqa: E402
from services import reminder_service as svc  # noqa: E402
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


def run():
    app = create_app()
    with app.app_context():
        enabled, w1, w2, mail_mode = svc.load_reminder_config()
        if not enabled:
            return {"enabled": False, "message": "提醒未启用"}
        today = date.today()

        items = svc.collect_hits(today, w1, w2)
        fresh, skipped = svc.dedupe_today(items, today)
        by_recipient = svc.group_by_recipient(fresh, mail_mode)

        sent, failed = 0, 0
        for email, group in by_recipient.items():
            body = svc.build_mail_body(group, today)
            ok, _message = send_mail(f"到期提醒（{today:%Y-%m-%d}）", body, email)
            if ok:
                sent += 1
            else:
                failed += 1

        svc.write_reminder_logs(fresh, today)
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
