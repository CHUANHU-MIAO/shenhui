"""通知投递作业：把待发邮件副本（channel=email / status=pending）投递出去。

由计划任务周期性调用（与 ``jobs/reminder_job.py`` 同一写法：本文件只做
"进程 + 应用上下文 + 提交"这一 I/O 边界，投递规则全在
``services/notification_service.py``）。

站内待办在 ``emit`` 时即已 ``sent``（行本身即待办），本作业**只补发邮件副本**：
成功置 ``sent``；失败累加重试，满 3 次降级为 ``failed``，仅保留站内待办。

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


def run(limit=200):
    """投递待发邮件副本并提交，返回 ``{"sent", "failed", "degraded"}``。"""
    from flask import has_app_context

    if has_app_context():
        stats = svc.deliver_pending(limit=limit)
        db.session.commit()
        return stats

    app = create_app()
    with app.app_context():
        stats = svc.deliver_pending(limit=limit)
        db.session.commit()
        db.session.remove()
        return stats


if __name__ == "__main__":
    print(run())
