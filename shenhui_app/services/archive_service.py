"""档案管理工作台服务。

权限口径（2026-12-16 客户答复 §三-1 起，按档案可配置）：

* **基线角色口径**（保持旧行为零收窄）：员工看/管自己上传的档案；部门经理
  看/管本部门；总经理与超级管理员看/管全部。
* **按档案可见范围** ``visibility``：``private`` 仅本人 / ``dept`` 本部门 /
  ``all`` 全公司 / ``specified`` 指定部门或人员。可见范围是在角色基线之上的
  **追加授权**（只放宽不收窄），解决「公司制度文件全公司可读」「部门共享」
  「战略文件对指定协作人员开放」等场景。
* **动作级作用域** ``perm_view/download/edit/delete/share``：查看、下载、
  上传/编辑、删除、生成分享链接分别控制；取值同 visibility 枚举，或
  ``inherit`` 表示该动作继承档案可见范围。默认 ``inherit`` + visibility=
  ``dept``，与旧「能看到即可操作」口径一致。
* 指定范围存 ``visible_dept_ids`` / ``visible_user_ids``（JSON 数组文本）。

所有判定一律在服务端（本模块）强制，路由只做参数转发；权限调整、下载与
分享均写 ``op_logs`` 留痕。文件实体复用通用 Attachment（biz_type='archive'）
与 FileShare（下载/分享链接）。
"""
import json
import secrets
import uuid
from datetime import datetime, timedelta

from sqlalchemy import and_, cast, false, or_, true
from sqlalchemy.dialects.postgresql import JSONB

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

# 可见范围 / 动作作用域枚举
SCOPE_BASELINE = "baseline"   # 沿用角色基线（员工本人 / 部门经理本部门 / GM 超管全部）
SCOPE_PRIVATE = "private"
SCOPE_DEPT = "dept"
SCOPE_ALL = "all"
SCOPE_SPECIFIED = "specified"
SCOPE_INHERIT = "inherit"
VISIBILITY_VALUES = (
    SCOPE_BASELINE, SCOPE_PRIVATE, SCOPE_DEPT, SCOPE_ALL, SCOPE_SPECIFIED,
)
ACTION_SCOPE_VALUES = VISIBILITY_VALUES + (SCOPE_INHERIT,)
ACTIONS = ("view", "download", "edit", "delete", "share")
ACTION_LABELS = {
    "view": "查看", "download": "下载", "edit": "上传/编辑",
    "delete": "删除", "share": "生成分享链接",
}


class ArchiveError(Exception):
    """业务校验失败（路由转 flash）。"""


class ArchivePermissionError(ArchiveError):
    """无权访问/操作（路由转 403）。"""


# ---------------------------------------------------------------- 权限判定

def _role(actor):
    return role_of(actor)


def _id_list(value):
    """JSON 数组文本 → int 集合；非法/空值返回空集合（不抛错）。"""
    if not value:
        return set()
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return set()
    if not isinstance(data, (list, tuple, set)):
        return set()
    result = set()
    for item in data:
        try:
            result.add(int(item))
        except (TypeError, ValueError):
            continue
    return result


def _baseline_allowed(archive, actor, role):
    """角色基线：SUPER/GM 全部；MANAGER 本部门；STAFF 仅本人。"""
    if role in (SUPER, GM):
        return True
    if archive is None or actor is None:
        return False
    uid = getattr(actor, "id", None)
    dept_id = getattr(actor, "dept_id", None)
    if role == MANAGER:
        return bool(dept_id) and archive.dept_id == dept_id
    if role == STAFF:
        return bool(uid) and archive.owner_id == uid
    return False


def _scope_allows(archive, actor, scope):
    """档案级作用域判定（在角色基线之上追加授权）。"""
    if not scope or scope in (SCOPE_INHERIT, SCOPE_BASELINE):
        return False   # 基线已由 _baseline_allowed 判定，此处不加码
    uid = getattr(actor, "id", None)
    dept_id = getattr(actor, "dept_id", None)
    if scope == SCOPE_ALL:
        return uid is not None
    if scope == SCOPE_PRIVATE:
        return bool(uid) and archive.owner_id == uid
    if scope == SCOPE_DEPT:
        return bool(dept_id) and archive.dept_id == dept_id
    if scope == SCOPE_SPECIFIED:
        users = _id_list(archive.visible_user_ids)
        depts = _id_list(archive.visible_dept_ids)
        return (bool(uid) and uid in users) or (bool(dept_id) and dept_id in depts)
    return False


def _effective_scope(archive, action):
    if action == "view":
        return archive.visibility or SCOPE_BASELINE
    scope = getattr(archive, f"perm_{action}", None) or SCOPE_INHERIT
    return archive.visibility if scope == SCOPE_INHERIT else scope


def can(archive, actor, action="view"):
    """服务端唯一授权判定：某人能否对某档案执行某动作。"""
    if archive is None or actor is None or action not in ACTIONS:
        return False
    if archive.status != ARCHIVE_STATUS_ACTIVE:
        return False
    role = _role(actor)
    if role in (SUPER, GM):
        return True
    if _baseline_allowed(archive, actor, role):
        return True
    return _scope_allows(archive, actor, _effective_scope(archive, action))


def can_view(archive, actor):
    return can(archive, actor, "view")


def can_manage(archive, actor):
    """兼容旧调用：管理权按「上传/编辑」口径。"""
    return can(archive, actor, "edit")


def can_manage_permissions(archive, actor):
    """调整可见范围/动作权限：管理身份（部门经理/总经理/超管）且有编辑权。"""
    if archive is None or actor is None or _role(actor) not in (MANAGER, GM, SUPER):
        return False
    return can(archive, actor, "edit")


def assert_view(archive, actor):
    if not can_view(archive, actor):
        raise ArchivePermissionError("无权查看该档案")


def assert_manage(archive, actor):
    if not can_manage(archive, actor):
        raise ArchivePermissionError("无权管理该档案")


def _scope_sql(scope, uid, dept_id):
    """枚举作用域字面量 → SQL 条件（与 _scope_allows 同口径）。"""
    if scope == SCOPE_SPECIFIED:
        clauses = []
        if uid:
            clauses.append(cast(Archive.visible_user_ids, JSONB).contains([uid]))
        if dept_id:
            clauses.append(cast(Archive.visible_dept_ids, JSONB).contains([dept_id]))
        return or_(*clauses) if clauses else false()
    if scope == SCOPE_PRIVATE:
        return Archive.owner_id == uid if uid else false()
    if scope == SCOPE_DEPT:
        return Archive.dept_id == dept_id if dept_id else false()
    if scope == SCOPE_ALL:
        return true() if uid else false()
    # baseline / inherit 不追加授权（基线已在 visible_query 里单独加）
    return false()


def _column_scope_sql(column, uid, dept_id, scopes):
    """逐行枚举作用域列取值 → SQL 条件。"""
    return or_(*[
        and_(column == scope, _scope_sql(scope, uid, dept_id))
        for scope in scopes
    ])


def _visibility_sql(uid, dept_id):
    return _column_scope_sql(Archive.visibility, uid, dept_id, VISIBILITY_VALUES)


def _action_sql(action_column, uid, dept_id):
    """动作作用域列（含 inherit → 回落到逐行 visibility）→ SQL 条件。"""
    direct = _column_scope_sql(
        action_column, uid, dept_id,
        tuple(s for s in ACTION_SCOPE_VALUES if s != SCOPE_INHERIT),
    )
    inherited = and_(action_column == SCOPE_INHERIT, _visibility_sql(uid, dept_id))
    return or_(direct, inherited)
def visible_query(actor, action="view"):
    """当前账号对某动作有权的档案查询（仅有效档案），保持返回 Query。"""
    query = Archive.query.filter(Archive.status == ARCHIVE_STATUS_ACTIVE)
    role = _role(actor)
    if role in (SUPER, GM):
        return query
    uid = getattr(actor, "id", None)
    dept_id = getattr(actor, "dept_id", None)
    if not uid:
        return query.filter(false())
    clauses = []
    if role == MANAGER and dept_id:
        clauses.append(Archive.dept_id == dept_id)
    elif role == STAFF:
        clauses.append(Archive.owner_id == uid)
    if action == "view":
        clauses.append(_visibility_sql(uid, dept_id))
    else:
        clauses.append(_action_sql(getattr(Archive, f"perm_{action}"), uid, dept_id))
    return query.filter(or_(*clauses))


# ---------------------------------------------------------------- 查询

def enabled_categories():
    rows = (
        DictItem.query.filter_by(category="archive_category", status="启用")
        .order_by(DictItem.sort, DictItem.id).all()
    )
    return [(r.value, r.label) for r in rows]


def category_label(value):
    if not value:
        return "—"
    row = DictItem.query.filter_by(category="archive_category", value=value).first()
    return row.label if row is not None else value


def list_archives(actor, category="", keyword="", page=1, per_page=20):
    query = visible_query(actor, "view")
    if category:
        query = query.filter(Archive.category == category)
    if keyword:
        like = f"%{keyword}%"
        query = query.filter(or_(
            Archive.title.ilike(like), Archive.archive_no.ilike(like),
            Archive.owner_name.ilike(like),
        ))
    total = query.count()
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, page), pages)
    rows = (query.order_by(Archive.created_at.desc(), Archive.id.desc())
            .offset((page - 1) * per_page).limit(per_page).all())
    return rows, total, page, pages


def active_attachment(archive):
    if archive is None or archive.id is None:
        return None
    return (
        Attachment.query.filter_by(
            biz_type=BIZ_TYPE, biz_id=archive.id, status="active")
        .order_by(Attachment.id.desc()).first()
    )


def list_shares(actor, limit=50):
    ids = [a.id for a in visible_query(actor, "view").all()]
    if not ids:
        return []
    return (
        FileShare.query.join(Attachment, FileShare.attachment_id == Attachment.id)
        .filter(Attachment.biz_type == BIZ_TYPE, Attachment.biz_id.in_(ids))
        .order_by(FileShare.created_at.desc(), FileShare.id.desc())
        .limit(limit).all()
    )


def get_or_403(aid, actor, action="view"):
    archive = db.session.get(Archive, aid)
    if archive is None or archive.status != ARCHIVE_STATUS_ACTIVE:
        raise ArchiveError("档案不存在或已作废")
    if action == "manage":  # 兼容旧调用
        action = "edit"
    if not can(archive, actor, action):
        raise ArchivePermissionError("无权访问或操作该档案")
    return archive


# ---------------------------------------------------------------- 写入

def _next_archive_no(archive):
    return f"DA-{datetime.now().year}-{archive.id:04d}"


def _parse_ids(raw):
    """表单多值（getlist 或逗号串）→ int 集合。"""
    if raw is None:
        return set()
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    result = set()
    for item in items:
        for part in str(item).split(","):
            part = part.strip()
            if part.isdigit():
                result.add(int(part))
    return result


def _permission_form(form):
    """从表单读取可见范围/动作权限/指定范围，含校验。"""
    visibility = (form.get("visibility") or SCOPE_BASELINE).strip()
    if visibility not in VISIBILITY_VALUES:
        raise ArchiveError("可见范围取值不合法")
    scopes = {}
    for action in ACTIONS:
        scope = (form.get(f"perm_{action}") or SCOPE_INHERIT).strip()
        if scope not in ACTION_SCOPE_VALUES:
            raise ArchiveError(f"{ACTION_LABELS[action]}权限取值不合法")
        scopes[action] = scope
    if hasattr(form, "getlist"):
        depts = _parse_ids(form.getlist("visible_dept_ids"))
        users = _parse_ids(form.getlist("visible_user_ids"))
    else:
        depts = _parse_ids(form.get("visible_dept_ids"))
        users = _parse_ids(form.get("visible_user_ids"))
    if visibility == SCOPE_SPECIFIED and not (depts or users):
        raise ArchiveError("指定范围时请至少选择部门或人员")
    return visibility, scopes, depts, users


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
    visibility, scopes, depts, users = _permission_form(form)

    dept = db.session.get(Dept, getattr(actor, "dept_id", None)) if getattr(actor, "dept_id", None) else None
    archive = Archive(
        archive_no=f"TMP-{uuid.uuid4().hex[:16]}",
        title=title, category=category,
        owner_id=getattr(actor, "id", None),
        owner_name=user_name(getattr(actor, "id", None))
        or getattr(actor, "real_name", "") or getattr(actor, "username", ""),
        dept_id=getattr(actor, "dept_id", None), remark=remark,
        status=ARCHIVE_STATUS_ACTIVE, visibility=visibility,
        visible_dept_ids=json.dumps(sorted(depts)) if depts else None,
        visible_user_ids=json.dumps(sorted(users)) if users else None,
        perm_view=scopes["view"], perm_download=scopes["download"],
        perm_edit=scopes["edit"], perm_delete=scopes["delete"],
        perm_share=scopes["share"],
    )
    db.session.add(archive)
    try:
        db.session.flush()
        archive.archive_no = _next_archive_no(archive)
        att = save_attachment(
            file_storage, BIZ_TYPE, archive.id, getattr(actor, "id", None),
            dept.name if dept is not None else None,
        )
        if att is None:
            raise ArchiveError("请选择要上传的档案文件")
        db.session.flush()
        write_log(
            "上传档案", "档案", archive.archive_no,
            f"{title} / {category_label(category)} / {att.original_name} / 可见范围 {visibility}",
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


def update_permissions(aid, form, actor):
    """按档案调整可见范围与动作权限（服务端强制 + 留痕）。"""
    archive = get_or_403(aid, actor, "edit")
    if not can_manage_permissions(archive, actor):
        raise ArchivePermissionError("仅管理身份可调整档案权限")
    visibility, scopes, depts, users = _permission_form(form)
    before = (
        f"visibility={archive.visibility}; "
        + "; ".join(f"perm_{a}={getattr(archive, f'perm_{a}')}" for a in ACTIONS)
        + f"; depts={archive.visible_dept_ids}; users={archive.visible_user_ids}")
    archive.visibility = visibility
    archive.visible_dept_ids = json.dumps(sorted(depts)) if depts else None
    archive.visible_user_ids = json.dumps(sorted(users)) if users else None
    for action in ACTIONS:
        setattr(archive, f"perm_{action}", scopes[action])
    after = (
        f"visibility={visibility}; "
        + "; ".join(f"perm_{a}={scopes[a]}" for a in ACTIONS)
        + f"; depts={archive.visible_dept_ids}; users={archive.visible_user_ids}")
    write_log(
        "调整档案权限", "档案", archive.archive_no,
        f"{archive.title}；调整前[{before}]；调整后[{after}]",
        operator=user_name(getattr(actor, "id", None)),
    )
    db.session.commit()
    return archive


def delete_archive(aid, actor):
    archive = get_or_403(aid, actor, "delete")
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
    archive = get_or_403(aid, actor, "share")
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
        attachment_id=att.id, passcode=(passcode or "").strip() or None,
        expires_at=expires, created_by=getattr(actor, "id", None),
        created_name=user_name(getattr(actor, "id", None))
        or getattr(actor, "real_name", ""),
    )
    db.session.add(share)
    write_log(
        "生成档案分享链接", "档案", archive.archive_no,
        f"{archive.title} / 有效期 {hours or '永久'} 小时", operator=share.created_name,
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
    if not can(archive, actor, "share"):
        raise ArchivePermissionError("无权失效该分享链接")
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
