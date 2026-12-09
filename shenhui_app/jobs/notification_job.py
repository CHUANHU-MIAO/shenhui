"""通知投递作业：把待发邮件副本（channel=email / status=pending）投递出去。

由计划任务周期性调用（与 ``jobs/reminder_job.py`` 同一写法：本文件只做
"进程 + 应用上下文 + 提交"这一 I/O 边界，投递规则全在
``services/notification_service.py``）。

**一期邮件默认关闭**：系统设置 ``notification_email_enabled`` 不为 ``"1"`` 时，
``run`` 直接返回 ``{"sent": 0, "failed": 0, "degraded": 0, "disabled": True}``，
不查询 ``notification_logs``、不调用 SMTP；邮件投递代码保留，后续开启即可复用。

开关打开后，本作业**只补发邮件副本**：成功置 ``sent``；失败累加重试，满 3 次
降级为 ``failed``，仅保留站内待办。

手动运行::

    .\\.venv\\Scripts\\python.exe -m jobs.notification_job
"""
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from services import notification_service as svc  # noqa: E402


#: 邮件开关关闭时的返回值；``disabled=True`` 便于计划任务日志区分“无邮件可发”。
DISABLED_RESULT = {"sent": 0, "failed": 0, "degraded": 0, "disabled": True}


def _run(limit):
    """在已有应用上下文中执行：先判开关，再投递。"""
    if not svc.email_enabled():
        # 只读设置键，不触碰 notification_logs、不发信。
        return dict(DISABLED_RESULT)
    stats = svc.deliver_pending(limit=limit)
    db.session.commit()
    return stats


def run(limit=200):
    """投递待发邮件副本并提交，返回 ``{"sent", "failed", "degraded"}``。

    邮件开关关闭时返回 ``DISABLED_RESULT``（含 ``disabled=True``），不查通知表。
    """
    from flask import has_app_context

    if has_app_context():
        return _run(limit)

    app = create_app()
    with app.app_context():
        try:
            return _run(limit)
        finally:
            db.session.remove()


if __name__ == "__main__":
    print(run())
