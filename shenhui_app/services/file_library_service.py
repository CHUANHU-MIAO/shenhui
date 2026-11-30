"""M4 统一文件库服务：跨业务聚合附件、专属链接分享、版本视图。

复用既有 Attachment 表，不搬文件；分享链接用随机 token，不暴露存储路径。
"""
import secrets
import uuid
from datetime import datetime, timedelta

from extensions import db
from models import Attachment, FileShare
from utils.audit import write_log

BIZ_LABELS = {
    "contract": "合同", "expiry": "时效文件", "customer": "客户档案",
    "invoice": "发票", "employee": "员工档案", "other": "其他",
}


class ValidationError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


def search_files(biz_type="", keyword="", limit=200):
    query = Attachment.query.filter(Attachment.status == "active")
    if biz_type:
        query = query.filter(Attachment.biz_type == biz_type)
    if keyword:
        query = query.filter(Attachment.original_name.ilike(f"%{keyword}%"))
    return query.order_by(Attachment.created_at.desc()).limit(limit).all()


def versions_of(original_name, biz_type=None, limit=20):
    """同名附件按上传时间倒序，作为简易版本历史。"""
    query = Attachment.query.filter(
        Attachment.status == "active", Attachment.original_name == original_name
    )
    if biz_type:
        query = query.filter(Attachment.biz_type == biz_type)
    return query.order_by(Attachment.created_at.desc()).limit(limit).all()


def create_share(attachment_id, hours, passcode, actor):
    """生成分享链接。hours<=0 表示永不过期。"""
    att = db.session.get(Attachment, attachment_id)
    if att is None or att.status != "active":
        raise ValidationError("附件不存在或已作废")
    try:
        hours = int(hours or 0)
    except (TypeError, ValueError):
        hours = 0
    hours = max(0, min(hours, 24 * 365))
    expires = datetime.now() + timedelta(hours=hours) if hours > 0 else None
    share = FileShare(
        token=uuid.uuid4().hex + secrets.token_hex(8),
        attachment_id=attachment_id,
        passcode=(passcode or "").strip() or None,
        expires_at=expires,
        created_by=actor.id if hasattr(actor, "id") else None,
        created_name=(actor.real_name or actor.username) if hasattr(actor, "username") else str(actor),
    )
    db.session.add(share)
    write_log("生成分享链接", "文件库", att.original_name,
              f"有效期 {hours or '永久'} 小时", operator=share.created_name, ip="本机")
    db.session.commit()
    return share


def validate_share(token, passcode=""):
    """校验分享链接：返回 (share, error)。"""
    share = FileShare.query.filter_by(token=token, status="有效").first()
    if share is None:
        return None, "链接不存在或已失效"
    if share.expires_at and share.expires_at < datetime.now():
        return None, "链接已过期"
    if share.passcode and share.passcode != (passcode or "").strip():
        return None, "提取码不正确"
    att = db.session.get(Attachment, share.attachment_id)
    if att is None or att.status != "active":
        return None, "文件已不可用"
    return share, None


def revoke_share(share_id, actor):
    share = db.session.get(FileShare, share_id) or raise_not_found()
    share.status = "已失效"
    write_log("失效分享链接", "文件库", share.token[:16],
              "手动失效", operator=actor, ip="本机")
    db.session.commit()
    return share


def raise_not_found():
    raise ValidationError("链接不存在")
