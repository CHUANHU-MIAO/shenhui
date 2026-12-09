"""邮件发送工具（SMTP）：加密方式推断、异常翻译、发信。

本模块由 ``jobs/reminder_job.py`` 原样迁出（行为不变），供提醒作业与
``services/notification_service.py``（邮件副本投递）共用同一处 I/O 边界。

约定：**未配置 SMTP 或收件人一律返回 ``(False, 原因)``，绝不抛异常**，
调用方按返回值计数、写通知日志，不需要 try/except。
"""
import smtplib
from email.message import EmailMessage

from models import get_setting


def smtp_security(host, port, getter=None):
    """确定加密方式。老库只有 smtp_use_tls，按端口兼容推断。

    ``getter`` 仅用于 ``jobs/reminder_job.py`` 这类需要把配置读取路由到自己模块
    命名空间（便于 `patch.object(reminder_job, "get_setting")`）的委托方，默认用
    本模块的 ``models.get_setting``。
    """
    gs = getter or get_setting
    mode = (gs("smtp_security", "") or "").strip()
    if mode in ("starttls", "ssl", "none"):
        return mode
    if str(gs("smtp_use_tls", "0")) == "1":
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


def send_mail(subject, body, recipient, getter=None):
    """发送单封邮件，返回 ``(ok, message)``；未配置/失败都不抛异常。"""
    gs = getter or get_setting
    host = (gs("smtp_host", "") or "").strip()
    recipient = (recipient or "").strip()
    if not host or not recipient:
        return False, "未配置 SMTP 或收件人"
    try:
        port = int(gs("smtp_port", "25") or 25)
    except (TypeError, ValueError):
        return False, "SMTP 端口必须是数字，请到「邮件设置」检查"
    user = (gs("smtp_user", "") or "").strip()
    password = gs("smtp_password", "") or ""
    security = smtp_security(host, port, getter=gs)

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
