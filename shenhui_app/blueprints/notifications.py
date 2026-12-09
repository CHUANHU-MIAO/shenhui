"""站内待办（通知日志）表现层。

一期只做**只读列表**：不标记已读、不发邮件、不改通知状态。数据来源是
``notification_logs``，权限口径只有一条——**只能看当前登录人自己的记录**。
因此这里不使用模块权限矩阵，也不接数据范围函数：``user_id`` 是唯一的过滤根。

* ``GET /notifications``：按渠道 / 状态 / 事件筛选 + 分页，按 ``created_at`` 倒序；
* 导航角标 ``notification_pending_count``：只统计当前登录人的 ``pending`` 条数，
  供 ``templates/base.html`` 显示。

分页参数 ``page_size`` 上限 100，防止一次拉全表；非法值回落到默认 20。
"""
from flask import Blueprint, render_template, request
from flask_login import current_user, login_required

from models import NotificationLog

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
# 已登记的事件编码 → 中文名。未登记的事件直接显示编码，便于排查新增事件。
EVENT_LABELS = {
    "coowner.added": "新增协办人",
    "coowner.removed": "解除协办人",
    "recycle.candidate": "回收候选",
    "recycle.review": "回收复核",
    "agent_todo": "智能体待办",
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
    """当前登录人的**站内**待办数；邮件副本的 pending 是发送队列，不计入待办角标。"""
    try:
        return NotificationLog.query.filter_by(
            user_id=user_id, status="pending", channel="inapp"
        ).count()
    except Exception:
        return 0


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

    page_size = max(1, min(_int_arg("page_size", DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE))
    page_num = max(1, _int_arg("page", 1))

    query = NotificationLog.query.filter(NotificationLog.user_id == current_user.id)
    if channel:
        query = query.filter(NotificationLog.channel == channel)
    if status:
        query = query.filter(NotificationLog.status == status)
    if event:
        query = query.filter(NotificationLog.event == event)

    page = query.order_by(
        NotificationLog.created_at.desc(), NotificationLog.id.desc()
    ).paginate(page=page_num, per_page=page_size, error_out=False)

    filters = {"channel": channel, "status": status, "event": event}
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
