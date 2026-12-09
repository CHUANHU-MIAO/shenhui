"""通知投递核心（V1.3 P1「邮件提醒副本与重试降级」）。

设计口径（与 V1.3 §1.1「SMTP：站内待办为主，邮件为提醒副本」一致）：

* **站内待办为主**：``emit`` 为每个收件人写一条 ``channel=inapp`` 的
  ``notification_logs``，状态为 ``pending``——**行本身即待办**；已读状态由
  ``read_at`` 表达（``NULL`` = 未读），不靠 ``status`` 表达“已处理”。
  前端按 ``event`` / ``object_id`` 渲染，无需正文字段。
* **邮件为提醒副本（一期默认关闭）**：只有系统设置
  ``notification_email_enabled = '1'`` 时才对每个收件人另写一条
  ``channel=email`` 的行，初始 ``pending``；由 ``deliver_pending`` 异步发送，
  失败 ``retry_count+1``，累计 3 次仍失败则置 ``failed``，**降级为仅站内待办、
  不再重试**。开关关闭时 ``emit`` 不生成 email 行，``jobs/notification_job``
  直接跳过，邮件代码保留以便后续开启。
* **与业务同事务**：``emit`` 只 ``flush`` 不 ``commit``，由调用方（业务用例）
  统一提交或回滚，保证「业务回滚时通知行一起消失」。

隐私红线：``notification_logs`` **没有正文字段**，因此邮件正文只能由
``build_email_body`` 按「事项 / 客户名称 / 站内链接」重建，从**结构上**杜绝把
电话、金额、联系人等敏感字段拼进邮件（AGENTS §7.6 敏感信息泄露）。

下游按此接口编码：``emit`` / ``deliver_pending`` / ``build_email_body``。
"""
from datetime import date, datetime, time

from extensions import db
from models import Customer, NotificationLog, User, get_setting
from utils.mailer import send_mail

# 渠道
CHANNEL_INAPP = "inapp"
CHANNEL_EMAIL = "email"
NOTIFY_CHANNELS = (CHANNEL_INAPP, CHANNEL_EMAIL)

#: 邮件副本总开关（系统设置）。一期默认关闭：只投站内待办，不生成 email 行。
EMAIL_ENABLED_SETTING = "notification_email_enabled"
EMAIL_ENABLED_DEFAULT = "0"

#: ``emit`` 的默认渠道。单独命名是为了区分「调用方没传 channels」与「显式只投
#: 站内」：前者在邮件开关打开时应补上邮件副本，后者必须保持静默（例如协办
#: 目标人只收站内待办，不收邮件）。
DEFAULT_EMIT_CHANNELS = ("inapp",)

# 状态
STATUS_PENDING = "pending"
STATUS_SENT = "sent"
STATUS_FAILED = "failed"

#: 邮件副本最大重试次数；达到即降级为仅站内待办（不再重试）。
MAX_EMAIL_RETRY = 3

#: 事项标签（邮件正文的「事项」行）：事件编码 -> 人话。
#: 未登记的事件回退到事件编码本身。
EVENT_LABELS = {
    "recycle.candidate": "客户回收候选待复核",
    "recycle.review": "回收复核结论通知",
    "coowner.added": "客户新增协办人",
    "coowner.removed": "客户协办关系解除",
    "agent_todo": "客户关系智能体待办",
    "claim.submitted": "客户认领申请待审批",
    "claim.approved": "客户认领已通过",
    "claim.rejected": "客户认领被驳回",
    "release.applied": "客户释放申请待审批",
    "release.approved": "客户释放申请已通过",
    "release.rejected": "客户释放申请被驳回",
    "customer.released": "客户已释放至公共池",
    "customer.locked": "客户已被锁定",
    "customer.unlocked": "客户已解锁",
    "stale.followup": "客户长期未跟进",
    "handover.pending": "离职员工有待交接客户",
}


def _event_label(event):
    return EVENT_LABELS.get(event) or (event or "业务待办")


def email_enabled():
    """邮件副本总开关；只有系统设置显式等于 ``"1"`` 才视为开启。

    默认值 ``"0"``（一期不发任何邮件）。读取失败/空值也按关闭处理，避免因
    配置表暂不可用而意外外发邮件。
    """
    try:
        raw = get_setting(EMAIL_ENABLED_SETTING, EMAIL_ENABLED_DEFAULT)
    except Exception:
        return False
    return str(raw or "").strip() == "1"


def build_email_body(event_label, customer_name, link):
    """邮件正文的唯一生成入口：**只含事项 / 客户名称 / 站内链接**。

    禁止拼接电话、金额、联系人等敏感字段——调用方不得绕过本函数自拼正文。
    """
    return (
        f"事项：{event_label or '业务待办'}\n"
        f"客户：{customer_name or '—'}\n"
        f"站内链接：{link or '—'}\n\n"
        "本邮件仅为站内待办的提醒副本，请登录平台在站内处理，请勿回复本邮件。"
    )


def _normalize_users(users):
    """把 User 对象 / id / 混合可迭代统一成存在的 User 对象列表。

    非法项（None、无 id、id 不存在、非 User 非 int）一律跳过，不抛异常。
    """
    if users is None:
        return []
    if isinstance(users, (User, int)):
        users = [users]
    result = []
    seen = set()
    for item in users:
        user = None
        if isinstance(item, User):
            user = item
        elif isinstance(item, int):
            user = db.session.get(User, item)
        else:
            uid = getattr(item, "id", None)
            if isinstance(uid, int):
                user = db.session.get(User, uid)
        if user is None or getattr(user, "id", None) is None:
            continue
        if user.id in seen:
            continue
        seen.add(user.id)
        result.append(user)
    return result


def _existing(channel, event, object_type, object_id, user_id):
    """查同一 (channel, event, object_type, object_id, user) **当天**是否已有行。

    去重窗口是“同一自然日”而不是永久：锁定/解锁、认领驳回后重新提交等事件
    在同一对象上可能跨日再次发生，永久去重会让第二次通知永远静默（D108）。
    同一天内的重复调用（双击、重试）仍然只留一条。
    """
    start_of_day = datetime.combine(date.today(), time.min)
    q = NotificationLog.query.filter(
        NotificationLog.channel == channel,
        NotificationLog.event == event,
        NotificationLog.object_type == object_type,
        NotificationLog.user_id == user_id,
        NotificationLog.created_at >= start_of_day,
    )
    if object_id is None:
        q = q.filter(NotificationLog.object_id.is_(None))
    else:
        q = q.filter(NotificationLog.object_id == object_id)
    return q.first()


def emit(event, object_type, object_id, users, title, body, link,
         channels=DEFAULT_EMIT_CHANNELS, dedupe_key=None, dedupe=True):
    """登记通知：站内待办为主；邮件副本仅在开关打开时生成。

    参数
    ----
    event       : 事件编码（如 ``coowner.added``；用于事项标签与去重）。
    object_type : 业务对象类型（如 ``customer``）。
    object_id   : 业务对象编号（如客户编号 ``customer_no``，长度 ≤64）。
    users       : 收件人，接受 User 对象或 id，或它们的可迭代。
    title/body/link : 供调用方语义传参；**不落库**（表无正文列）。邮件正文
                  由 ``build_email_body`` 从 event + 客户名 + 链接重建，
                  title/body 不进入邮件，避免敏感字段外泄。
    dedupe      : 默认按「自然日 + event/object/user」去重；用户主动创建待办
                  （如智能体 create_todo）传 ``False``——同一客户同一天可以有多条
                  不同标题的待办，不能被去重吞掉。
    channels    : 要投递的渠道子集，默认只投站内。**调用方省略 channels** 时，
                  邮件开关打开会补上 email 副本；显式传 ``("inapp",)`` 则
                  永远不生成邮件（用于只需要站内待办的收件人）。显式传
                  ``email`` 同样必须开关为 ``'1'`` 才会落库。
    dedupe_key  : 预留（当前 schema 无对应列，去重按 event/object/user 天然键）。

    返回：本次**新建**的 ``NotificationLog`` 列表（同事务，未 commit）。
    """
    created = []
    email_on = email_enabled()
    requested = set(ch for ch in channels if ch in NOTIFY_CHANNELS)
    if channels is DEFAULT_EMIT_CHANNELS and email_on:
        requested.add(CHANNEL_EMAIL)
    wanted = tuple(ch for ch in NOTIFY_CHANNELS if ch in requested)
    want_email = CHANNEL_EMAIL in wanted and email_on
    for user in _normalize_users(users):
        if CHANNEL_INAPP in wanted:
            if (not dedupe) or _existing(
                    CHANNEL_INAPP, event, object_type, object_id, user.id) is None:
                row = NotificationLog(
                    user_id=user.id,
                    channel=CHANNEL_INAPP,
                    event=event,
                    object_type=object_type,
                    object_id=object_id,
                    status=STATUS_PENDING,
                )
                db.session.add(row)
                created.append(row)
        if want_email:
            if (not dedupe) or _existing(
                    CHANNEL_EMAIL, event, object_type, object_id, user.id) is None:
                row = NotificationLog(
                    user_id=user.id,
                    channel=CHANNEL_EMAIL,
                    event=event,
                    object_type=object_type,
                    object_id=object_id,
                    status=STATUS_PENDING,
                    retry_count=0,
                )
                db.session.add(row)
                created.append(row)
    # 与业务同事务：只 flush 拿到主键，不 commit。
    db.session.flush()
    return created


def _recipient_of(row):
    user = row.user or db.session.get(User, row.user_id)
    return (getattr(user, "email", "") or "").strip()


def _customer_name(object_type, object_id):
    if object_type == "customer" and object_id:
        cust = Customer.query.filter_by(customer_no=object_id).first()
        if cust is not None:
            return cust.name
    return object_id or "—"


def _link(object_type, object_id):
    if object_type == "customer" and object_id:
        cust = Customer.query.filter_by(customer_no=object_id).first()
        if cust is not None:
            return f"/customers/{cust.id}"
    return "/"


def deliver_pending(limit=200):
    """投递待发邮件副本：成功置 ``sent``；失败 ``retry_count+1`` 并写 ``error_message``；
    达到 ``MAX_EMAIL_RETRY`` 置 ``failed``（降级为仅站内待办、不再重试）。

    只改本表状态，**不 commit**，由调用方提交。整体不抛异常（单行异常也吞掉计入失败）。
    返回 ``{"sent": n, "failed": n, "degraded": n}``。
    """
    stats = {"sent": 0, "failed": 0, "degraded": 0}
    try:
        rows = (
            NotificationLog.query
            .filter_by(channel=CHANNEL_EMAIL, status=STATUS_PENDING)
            .order_by(NotificationLog.id)
            .limit(limit)
            .all()
        )
    except Exception:  # 查询失败也不外抛（降级为无操作）
        return stats

    for row in rows:
        try:
            label = _event_label(row.event)
            name = _customer_name(row.object_type, row.object_id)
            link = _link(row.object_type, row.object_id)
            subject = f"【{label}】客户待办提醒"
            body = build_email_body(label, name, link)
            ok, message = send_mail(subject, body, _recipient_of(row))
        except Exception as exc:  # send_mail 约定不抛，但兜一层保证作业不中断
            ok, message = False, f"发送失败：{exc}"

        if ok:
            row.status = STATUS_SENT
            row.sent_at = datetime.now()
            row.error_message = None
            stats["sent"] += 1
        else:
            row.retry_count = int(row.retry_count or 0) + 1
            row.error_message = message
            stats["failed"] += 1
            if row.retry_count >= MAX_EMAIL_RETRY:
                row.status = STATUS_FAILED
                row.sent_at = None
                stats["degraded"] += 1
    db.session.flush()
    return stats
