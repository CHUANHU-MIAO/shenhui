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
from config import module_enabled  # noqa: E402
from extensions import db  # noqa: E402
from models import get_setting, set_setting  # noqa: E402
from services import reminder_service as svc  # noqa: E402
from utils.audit import write_log  # noqa: E402


def smtp_security(host, port):
    """确定加密方式。老库只有 smtp_use_tls，按端口兼容推断。"""
    mode = (get_setting("smtp_security", "") or "").strip()
    if mode in ("starttls", "ssl", "none"):
        return mode
    if str(get_setting("smtp_use_tls", "0")) == "1":
        return "starttls"
    return "ssl" if port == 465 else ("starttls" if port == 587 else "none")


def _mail_error_hint(exc, security, port):
    """把 SMTP 的英文异常翻成经办人能照着改的提示。"""
    text = str(exc)
    low = text.lower()
    if "unexpectedly closed" in low or "eof" in low or "connection reset" in low:
        return (
            f"连接被服务器关闭：加密方式与端口不匹配（当前 {security} / {port}）。"
            "QQ、163 邮箱请用 SSL/TLS + 465；企业邮箱常用 STARTTLS + 587。"
        )
    if "535" in text or "authentication" in low or "auth" in low:
        return "鉴权失败：请确认用的是邮箱授权码（不是登录密码），且发件账号与授权码匹配。"
    if "timed out" in low or "timeout" in low or "refused" in low:
        return "连接超时或被拒绝：检查服务器能否访问该 SMTP 地址与端口，以及防火墙放行情况。"
    if "certificate" in low or "ssl" in low and "unknown" in low:
        return "证书校验失败：服务器时间是否正确，或改用 STARTTLS + 587。"
    return f"发送失败：{text}"


def send_mail(subject, body, recipient):
    host = (get_setting("smtp_host", "") or "").strip()
    recipient = (recipient or "").strip()
    if not host or not recipient:
        return False, "未配置 SMTP 或收件人"
    try:
        port = int(get_setting("smtp_port", "25") or 25)
    except (TypeError, ValueError):
        return False, "SMTP 端口必须是数字，请到「邮件设置」检查"
    user = (get_setting("smtp_user", "") or "").strip()
    password = get_setting("smtp_password", "") or ""
    security = smtp_security(host, port)

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user or "shenhui@local"
    msg["To"] = recipient
    msg.set_content(body)
    try:
        if security == "ssl":
            server = smtplib.SMTP_SSL(host, port, timeout=15)
        else:
            server = smtplib.SMTP(host, port, timeout=15)
        with server:
            server.ehlo()
            if security == "starttls":
                server.starttls()
                server.ehlo()
            if user:
                server.login(user, password)
            server.send_message(msg)
        return True, f"发送成功（{security} / {port}）"
    except Exception as exc:
        return False, _mail_error_hint(exc, security, port)


def run():
    app = create_app()
    with app.app_context():
        # 交付模块开关优先：合同、时效都被关掉时整个作业跳过，不发信、不写
        # last_remind_at，也不产生“命中”假象（D107）。
        if not (module_enabled("contract") or module_enabled("expiry")):
            return {"enabled": False, "message": "合同/时效模块均已关闭，跳过提醒"}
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
