"""档案管理工作台服务。

权限口径（沿用客户档案）：
- 员工：只看自己上传（owner_id == 本人）的档案；
- 部门经理：看本部门（dept_id == 本人部门）的档案；
- 总经理 / 超级管理员：看全部。
档案管理对全部部门开放，不按销售部门白名单裁剪；权限全部在服务层强制。

文件实体复用通用 Attachment（biz_type='archive', biz_id=档案 id）与 FileShare
（生成下载/分享链接），上传/下载/分享/作废均写入操作日志。
"""
import secrets
import uuid
from datetime import datetime, timedelta

from domain.context import GM, MANAGER, STAFF, SUPER, role_of
from extensions import db
from models import Archive, Attachment, Dept, DictItem, FileShare
from utils.attachments import save_attachment, soft_delete_attachment
from utils.audit import write_log
from utils.people import user_name

ARCHIVE_STATUS_ACTIVE = "有效"
ARCHIVE_STATUS_DELETED = "已作废"
BIZ_TYPE = "archive"
SHARE_STATUS_ACTIVE = "有效"
SHARE_STATUS_REVOKED = "已失效"


class ArchiveError(Exception):
    """业务校验失败（路由转 flash）。"""


class ArchivePermissionError(ArchiveError):
    """无权访问/操作（路由转 403）。"""


# ---------------------------------------------------------------- 权限

def _role(actor):
    return role_of(actor)


def visible_query(actor):
    """当前账号可见的档案查询（仅有效档案）。"""
    query = Archive.query.filter(Archive.status == ARCHIVE_STATUS_ACTIVE)
    role = _role(actor)
    if role in (SUPER, GM):
        return query
    if role == MANAGER:
        dept_id = getattr(actor, "dept_id", None)
        if dept_id is None:
            return query.filter(Archive.id.is_(None))
        return query.filter(Archive.dept_id == dept_id)
    if role == STAFF:
        return query.filter(Archive.owner_id == getattr(actor, "id", None))
    return query.filter(Archive.id.is_(None))


def can_view(archive, actor):
    if archive is None or actor is None or archive.status != ARCHIVE_STATUS_ACTIVE:
        return False
    role = _role(actor)
    if role in (SUPER, GM):
        return True
    if role == MANAGER:
        return (
            getattr(actor, "dept_id", None) is not None
            and archive.dept_id == getattr(actor, "dept_id", None)
        )
    if role == STAFF:
        return archive.owner_id == getattr(actor, "id", None)
    return False


def can_manage(archive, actor):
    """能否作废/分享/管理该档案：与可见范围同口径（本人 / 本部门经理 / GM/超管）。"""
    return can_view(archive, actor)


def assert_view(archive, actor):
    if not can_view(archive, actor):
        raise ArchivePermissionError("无权查看该档案")


def assert_manage(archive, actor):
    if not can_manage(archive, actor):
        raise ArchivePermissionError("无权管理该档案")


# ---------------------------------------------------------------- 查询

def enabled_categories():
    rows = (
        DictItem.query.filter_by(category="archive_category", status="启用")
        .order_by(DictItem.sort, DictItem.id)
        .all()
    )
    return [(r.value, r.label) for r in rows]


def category_label(value):
    if not value:
        return "—"
    row = DictItem.query.filter_by(category="archive_category", value=value).first()
    return row.label if row is not None else value


def list_archives(actor, category="", keyword="", page=1, per_page=20):
    query = visible_query(actor)
    if category:
        query = query.filter(Archive.category == category)
    if keyword:
        like = f"%{keyword}%"
        query = query.filter(
            db.or_(
                Archive.title.ilike(like),
                Archive.archive_no.ilike(like),
                Archive.owner_name.ilike(like),
            )
        )
    total = query.count()
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, page), pages)
    rows = (
        query.order_by(Archive.created_at.desc(), Archive.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    return rows, total, page, pages


def active_attachment(archive):
    if archive is None or archive.id is None:
        return None
    return (
        Attachment.query.filter_by(
            biz_type=BIZ_TYPE, biz_id=archive.id, status="active"
        )
        .order_by(Attachment.id.desc())
        .first()
    )


def list_shares(actor, limit=50):
    ids = [a.id for a in visible_query(actor).all()]
    if not ids:
        return []
    return (
        FileShare.query.join(Attachment, FileShare.attachment_id == Attachment.id)
        .filter(
            Attachment.biz_type == BIZ_TYPE,
            Attachment.biz_id.in_(ids),
        )
        .order_by(FileShare.created_at.desc(), FileShare.id.desc())
        .limit(limit)
        .all()
    )


def get_or_403(aid, actor, manage=False):
    archive = db.session.get(Archive, aid)
    if archive is None or archive.status != ARCHIVE_STATUS_ACTIVE:
        raise ArchiveError("档案不存在或已作废")
    if manage:
        assert_manage(archive, actor)
    else:
        assert_view(archive, actor)
    return archive


# ---------------------------------------------------------------- 写入

def _next_archive_no(archive):
    return f"DA-{datetime.now().year}-{archive.id:04d}"


def create_archive(form, file_storage, actor):
    title = (form.get("title") or "").strip()
    category = (form.get("category") or "").strip()
    remark = (form.get("remark") or "").strip()
    if not title:
        raise ArchiveError("档案名称必填")
    if not category:
        raise ArchiveError("请选择档案类别")
    valid = {value for value, _label in enabled_categories()}
    if valid and category not in valid:
        raise ArchiveError("档案类别不在字典维护的启用项中")
    if file_storage is None or not (file_storage.filename or "").strip():
        raise ArchiveError("请选择要上传的档案文件")

    dept = db.session.get(Dept, getattr(actor, "dept_id", None)) if getattr(actor, "dept_id", None) else None
    archive = Archive(
        archive_no=f"TMP-{uuid.uuid4().hex[:16]}",
        title=title,
        category=category,
        owner_id=getattr(actor, "id", None),
        owner_name=user_name(getattr(actor, "id", None)) or getattr(actor, "real_name", "") or getattr(actor, "username", ""),
        dept_id=getattr(actor, "dept_id", None),
        remark=remark,
        status=ARCHIVE_STATUS_ACTIVE,
    )
    db.session.add(archive)
    try:
        db.session.flush()
        archive.archive_no = _next_archive_no(archive)
        att = save_attachment(
            file_storage, BIZ_TYPE, archive.id,
            getattr(actor, "id", None),
            dept.name if dept is not None else None,
        )
        if att is None:
            raise ArchiveError("请选择要上传的档案文件")
        db.session.flush()
        write_log(
            "上传档案", "档案", archive.archive_no,
            f"{title} / {category_label(category)} / {att.original_name}",
            operator=user_name(getattr(actor, "id", None)),
        )
        db.session.commit()
    except ArchiveError:
        db.session.rollback()
        raise
    except ValueError as exc:
        db.session.rollback()
        raise ArchiveError(str(exc)) from None
    return archive


def delete_archive(aid, actor):
    archive = get_or_403(aid, actor, manage=True)
    att = active_attachment(archive)
    if att is not None:
        soft_delete_attachment(att)
    archive.status = ARCHIVE_STATUS_DELETED
    write_log(
        "作废档案", "档案", archive.archive_no, archive.title,
        operator=user_name(getattr(actor, "id", None)),
    )
    db.session.commit()
    return archive


def create_share(aid, hours, passcode, actor):
    archive = get_or_403(aid, actor, manage=True)
    att = active_attachment(archive)
    if att is None:
        raise ArchiveError("该档案没有可下载的文件")
    try:
        hours = int(hours or 0)
    except (TypeError, ValueError):
        hours = 0
    hours = max(0, min(hours, 24 * 365))
    expires = datetime.now() + timedelta(hours=hours) if hours > 0 else None
    share = FileShare(
        token=uuid.uuid4().hex + secrets.token_hex(8),
        attachment_id=att.id,
        passcode=(passcode or "").strip() or None,
        expires_at=expires,
        created_by=getattr(actor, "id", None),
        created_name=user_name(getattr(actor, "id", None)) or getattr(actor, "real_name", ""),
    )
    db.session.add(share)
    write_log(
        "生成档案分享链接", "档案", archive.archive_no,
        f"{archive.title} / 有效期 {hours or '永久'} 小时",
        operator=share.created_name,
    )
    db.session.commit()
    return share


def revoke_share(share_id, actor):
    share = db.session.get(FileShare, share_id)
    if share is None:
        raise ArchiveError("分享链接不存在")
    att = db.session.get(Attachment, share.attachment_id)
    if att is None or att.biz_type != BIZ_TYPE:
        raise ArchiveError("分享链接不存在")
    archive = db.session.get(Archive, att.biz_id)
    if archive is None:
        raise ArchiveError("档案不存在")
    assert_manage(archive, actor)
    share.status = SHARE_STATUS_REVOKED
    write_log(
        "失效档案分享链接", "档案", archive.archive_no, archive.title,
        operator=user_name(getattr(actor, "id", None)),
    )
    db.session.commit()
    return share


def validate_share(token, passcode=""):
    """校验档案公开分享链接：返回 (share, error)。"""
    share = FileShare.query.filter_by(token=token, status=SHARE_STATUS_ACTIVE).first()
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
