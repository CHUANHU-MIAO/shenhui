"""到期提醒作业：编排服务层 + 邮件发送。每日由计划任务调用。

业务规则（窗口、分组、防重复）已在 services/reminder_service.py 与 domain/expiry.py，
本文件只负责"发邮件"这一 I/O 边界。
"""
import os
import sys
from datetime import date

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import create_app  # noqa: E402
from config import module_enabled  # noqa: E402
from extensions import db  # noqa: E402
from models import get_setting, set_setting  # noqa: E402
from services import reminder_service as svc  # noqa: E402
from utils.audit import write_log  # noqa: E402

# SMTP 发送实现已迁到 utils/mailer.py（供通知服务复用），此处**只做委托**并保留
# 模块级名字：``tests/test_settings_pages.py`` 既按 `reminder_job.send_mail` 打补丁，
# 又按 `reminder_job.get_setting` 打补丁验证 ``smtp_security`` 的推断逻辑，因此委托
# 函数必须把配置读取路由回**本模块**的 ``get_setting``（在调用时求值，补丁才生效）。
from utils.mailer import _mail_error_hint as _mail_error_hint_impl  # noqa: E402
from utils.mailer import send_mail as _send_mail_impl  # noqa: E402
from utils.mailer import smtp_security as _smtp_security_impl  # noqa: E402


def smtp_security(host, port):
    return _smtp_security_impl(host, port, getter=get_setting)


def _mail_error_hint(exc, security, port):
    return _mail_error_hint_impl(exc, security, port)


def send_mail(subject, body, recipient):
    return _send_mail_impl(subject, body, recipient, getter=get_setting)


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
