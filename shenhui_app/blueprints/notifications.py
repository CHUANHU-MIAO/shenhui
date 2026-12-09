"""站内待办（通知日志）表现层。

数据来源是 ``notification_logs``，权限口径只有一条——**只能看/改当前登录人
自己的记录**。因此这里不使用模块权限矩阵，也不接数据范围函数：``user_id``
是唯一的过滤根。

* ``GET /notifications``：按渠道 / 状态 / 事件 / 未读筛选 + 分页，按
  ``created_at`` 倒序；``unread=1`` 只看「站内且 ``read_at IS NULL``」。
* ``POST /notifications/<nid>/read``：仅本人、仅 ``channel=inapp`` 的行可标记
  已读；重复提交幂等。
* ``POST /notifications/read-all``：本人所有未读站内行置 ``read_at``。
* 导航角标 ``notification_pending_count``：只统计当前登录人的
  ``channel=inapp AND read_at IS NULL`` 条数，供 ``templates/base.html`` 显示。
* 邮件副本的发送状态仍在列表展示，但邮件行不参与已读/角标。

分页参数 ``page_size`` 上限 100，防止一次拉全表；非法值回落到默认 20。
"""
from datetime import datetime

from flask import Blueprint, abort, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from extensions import db
from models import NotificationLog
from services.notification_service import EVENT_LABELS

bp = Blueprint("notifications", __name__)

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100

CHANNEL_LABELS = {
    "inapp": "站内待办",
    "email": "邮件",
}
STATUS_LABELS = {
    "pending": "待处理",
    "sent": "已发送",
    "failed": "失败",
}


def _choice(value, allowed):
    """筛选值只接受白名单，空串表示不过滤。"""
    value = (value or "").strip()
    return value if value in allowed else ""


def _int_arg(name, default):
    try:
        return int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default


def _pending_count(user_id):
    """当前登录人的**未读站内**待办数；邮件副本不参与角标。

    口径固定为 ``channel='inapp' AND read_at IS NULL``，不看 ``status``：
    ``status`` 仍用于邮件发送队列，站内行的“已处理”只由 ``read_at`` 表达。
    """
    try:
        return NotificationLog.query.filter(
            NotificationLog.user_id == user_id,
            NotificationLog.channel == "inapp",
            NotificationLog.read_at.is_(None),
        ).count()
    except Exception:
        return 0


def _redirect_back():
    """读操作后回到列表并尽量保留筛选；只接受站内 ``/notifications`` 地址。"""
    target = (request.form.get("next") or "").strip()
    if target.startswith("/notifications") and not target.startswith("//"):
        return redirect(target)
    return redirect(url_for("notifications.inbox"))


@bp.app_context_processor
def inject_notification_pending_count():
    """所有页面都可用的导航角标变量；匿名用户恒为 0。"""
    count = 0
    if current_user.is_authenticated:
        count = _pending_count(current_user.id)
    return {"notification_pending_count": count}


@bp.route("/notifications")
@login_required
def inbox():
    channel = _choice(request.args.get("channel"), CHANNEL_LABELS)
    status = _choice(request.args.get("status"), STATUS_LABELS)
    event = (request.args.get("event") or "").strip()
    unread = "1" if (request.args.get("unread") or "").strip() == "1" else ""

    page_size = max(1, min(_int_arg("page_size", DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE))
    page_num = max(1, _int_arg("page", 1))

    query = NotificationLog.query.filter(NotificationLog.user_id == current_user.id)
    if channel:
        query = query.filter(NotificationLog.channel == channel)
    if status:
        query = query.filter(NotificationLog.status == status)
    if event:
        query = query.filter(NotificationLog.event == event)
    if unread:
        # 未读只对站内待办有意义；固定带上 inapp，避免把未发送的邮件副本算进来。
        query = query.filter(
            NotificationLog.channel == "inapp",
            NotificationLog.read_at.is_(None),
        )

    page = query.order_by(
        NotificationLog.created_at.desc(), NotificationLog.id.desc()
    ).paginate(page=page_num, per_page=page_size, error_out=False)

    filters = {"channel": channel, "status": status, "event": event, "unread": unread}
    base_args = {key: value for key, value in filters.items() if value}
    base_args["page_size"] = page_size

    return render_template(
        "notifications.html",
        items=page.items,
        page=page,
        page_num=page.page,
        pages=page.pages or 1,
        total=page.total,
        page_size=page_size,
        filters=filters,
        base_args=base_args,
        pending_count=_pending_count(current_user.id),
        channel_options=CHANNEL_LABELS.items(),
        status_options=STATUS_LABELS.items(),
        event_labels=EVENT_LABELS,
        channel_labels=CHANNEL_LABELS,
        status_labels=STATUS_LABELS,
    )


@bp.route("/notifications/<int:nid>/read", methods=["POST"])
@login_required
def mark_read(nid):
    """把本人的一条站内待办标为已读；他人/邮件行一律 404，重复提交幂等。"""
    row = db.session.get(NotificationLog, nid)
    if (
        row is None
        or row.user_id != current_user.id
        or row.channel != "inapp"
    ):
        abort(404)
    if row.read_at is None:
        row.read_at = datetime.now()
        db.session.commit()
    return _redirect_back()


@bp.route("/notifications/read-all", methods=["POST"])
@login_required
def mark_all_read():
    """把本人所有未读站内待办标为已读；邮件副本与已读行不动。"""
    NotificationLog.query.filter(
        NotificationLog.user_id == current_user.id,
        NotificationLog.channel == "inapp",
        NotificationLog.read_at.is_(None),
    ).update(
        {NotificationLog.read_at: datetime.now()},
        synchronize_session=False,
    )
    db.session.commit()
    return _redirect_back()
