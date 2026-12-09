"""客户停滞提醒作业：为停滞私有客户生成站内待办和邮件副本。

V1.3 R5-3：距最近一次进展超过 ``crm_stale_days``（默认 30 天）的客户，
向主负责人及其部门经理推送站内待办并同步邮件提醒。

本文件只做进程、应用上下文与提交边界；通知去重由
``notification_service.emit`` 按自然日、事件、客户和收件人完成。

手动运行::

    D:\\opc\\shenhui\\shenhui\\.venv\\Scripts\\python.exe shenhui_app\\jobs\\stale_job.py
"""
import argparse
import os
import sys
from datetime import date

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import create_app  # noqa: E402
from config import DEPT_MANAGER, crm_stale_days  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, Role, User  # noqa: E402
from services import notification_service  # noqa: E402

EVENT_STALE_FOLLOWUP = "stale.followup"


def _dept_manager(dept_id):
    if not dept_id:
        return None
    return (
        User.query
        .join(Role, User.role_id == Role.id)
        .filter(
            User.dept_id == dept_id,
            User.status == "启用",
            Role.name == DEPT_MANAGER,
        )
        .first()
    )


def _last_progress_date(customer):
    if customer.last_followup_at is not None:
        return customer.last_followup_at.date()
    if customer.last_followup_date is not None:
        return customer.last_followup_date
    if customer.created_at is not None:
        return customer.created_at.date()
    return None


def _run(today=None):
    today = today or date.today()
    threshold = crm_stale_days()
    customers = (
        Customer.query
        .filter(
            Customer.is_deleted.is_(False),
            Customer.pool_status == pool_rules.PRIVATE,
            Customer.owner_id.isnot(None),
        )
        .order_by(Customer.id)
        .all()
    )

    stale = []
    created = []
    for customer in customers:
        last_progress = _last_progress_date(customer)
        if last_progress is None:
            continue
        days = (today - last_progress).days
        if days <= threshold:
            continue
        stale.append(customer)
        owner = customer.owner or db.session.get(User, customer.owner_id)
        manager = _dept_manager(customer.dept_id)
        created.extend(notification_service.emit(
            EVENT_STALE_FOLLOWUP,
            "customer",
            customer.customer_no,
            [owner, manager],
            f"客户停滞提醒（超过 {threshold} 天）",
            f"客户已 {days} 天无新进展，请及时补充跟进。",
            f"/customers/{customer.id}",
        ))

    db.session.commit()
    return {
        "threshold": threshold,
        "scanned": len(customers),
        "stale": len(stale),
        "created": len(created),
    }


def run(today=None):
    """执行停滞扫描；已有应用上下文时直接复用，否则创建独立应用上下文。"""
    from flask import has_app_context

    if has_app_context():
        return _run(today=today)

    app = create_app()
    with app.app_context():
        stats = _run(today=today)
        db.session.remove()
        return stats


def main(argv=None):
    parser = argparse.ArgumentParser(description="客户停滞提醒")
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        default=None,
        help="按指定自然日扫描（YYYY-MM-DD），默认今天",
    )
    args = parser.parse_args(argv)
    result = run(today=args.date or date.today())
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
