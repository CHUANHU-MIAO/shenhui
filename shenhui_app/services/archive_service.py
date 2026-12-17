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
#: 界面上可单独设置的后续动作（“查看”由可见范围直接决定，不再重复设置）。
ACTION_UI_ORDER = ("download", "edit", "delete", "share")
VISIBILITY_LABELS = {
    SCOPE_BASELINE: "沿用角色基线（推荐）",
    SCOPE_PRIVATE: "仅上传人本人",
    SCOPE_DEPT: "本部门全员",
    SCOPE_ALL: "全公司",
    SCOPE_SPECIFIED: "指定部门/人员",
}


def _normalized_visibility(value):
    """未知/历史脏值按最小基线处理。"""
    return value if value in VISIBILITY_VALUES else SCOPE_BASELINE


def allowed_action_scopes(visibility):
    """某可见范围下，服务端允许的动作作用域（只能等于或小于可见范围）。

    ``private`` 对任何可见范围都是合法的收窄；``dept`` 仅能出现在本部门/
    全公司可见范围；``all`` 仅当可见范围本身就是全公司；``specified`` 仅在
    指定范围模式下有意义。界面上会隐藏与“同可见范围”重复的选项，服务端仍
    接受这些等价取值以兼容已保存的旧配置。
    """
    visibility = _normalized_visibility(visibility)
    scopes = [SCOPE_INHERIT, SCOPE_PRIVATE]
    if visibility in (SCOPE_DEPT, SCOPE_ALL):
        scopes.append(SCOPE_DEPT)
    if visibility == SCOPE_ALL:
        scopes.append(SCOPE_ALL)
    if visibility == SCOPE_SPECIFIED:
        scopes.append(SCOPE_SPECIFIED)
    return tuple(scopes)


def action_scope_options(visibility):
    """给界面下拉用的精简选项：只列比可见范围更小的作用域。"""
    visibility = _normalized_visibility(visibility)
    default_labels = {
        SCOPE_ALL: "全公司（默认）",
        SCOPE_DEPT: "本部门全员（默认）",
        SCOPE_SPECIFIED: "同指定范围（默认）",
        SCOPE_PRIVATE: "仅上传人本人（默认）",
        SCOPE_BASELINE: "沿用角色基线（默认）",
    }
    options = [(SCOPE_INHERIT, default_labels[visibility])]
    if visibility == SCOPE_ALL:
        options.extend([
            (SCOPE_DEPT, "本部门全员"),
            (SCOPE_PRIVATE, "仅上传人本人"),
        ])
    elif visibility in (SCOPE_DEPT, SCOPE_SPECIFIED):
        options.append((SCOPE_PRIVATE, "仅上传人本人"))
    return tuple(options)


def permission_ui_rules():
    """模板/前端共享的可见范围 → 可选动作作用域映射。"""
    return {
        visibility: [
            {"value": value, "label": label}
            for value, label in action_scope_options(visibility)
        ]
        for visibility in VISIBILITY_VALUES
    }


def _normalized_action_scope(visibility, stored):
    """把动作作用域限制在可见范围内；历史非法值 fail-closed 为仅本人。"""
    visibility = _normalized_visibility(visibility)
    raw = (stored or SCOPE_INHERIT).strip()
    if raw == SCOPE_INHERIT:
        return visibility
    if raw == SCOPE_BASELINE:
        return SCOPE_PRIVATE
    if raw not in allowed_action_scopes(visibility):
        return SCOPE_PRIVATE
    return raw


def _display_action_scope(visibility, stored):
    """编辑表单回显：与可见范围等价的作用域统一显示为“同可见范围”。"""
    visibility = _normalized_visibility(visibility)
    if visibility in (SCOPE_BASELINE, SCOPE_PRIVATE):
        return SCOPE_INHERIT
    normalized = _normalized_action_scope(visibility, stored)
    return SCOPE_INHERIT if normalized == visibility else normalized


def permission_form_state(archive=None):
    """上传/编辑权限表单的初始值（可回显历史值并做合法性归一）。"""
    if archive is None:
        visibility = SCOPE_BASELINE
        dept_ids = []
        user_ids = []
        scopes = {action: SCOPE_INHERIT for action in ACTIONS}
    else:
        visibility = _normalized_visibility(archive.visibility)
        specified = visibility == SCOPE_SPECIFIED
        dept_ids = sorted(_id_list(archive.visible_dept_ids)) if specified else []
        user_ids = sorted(_id_list(archive.visible_user_ids)) if specified else []
        scopes = {
            action: (
                SCOPE_INHERIT if action == "view"
                else _display_action_scope(
                    visibility, getattr(archive, f"perm_{action}", SCOPE_INHERIT)
                )
            )
            for action in ACTIONS
        }
    return {
        "visibility": visibility,
        "scopes": scopes,
        "dept_ids": dept_ids,
        "user_ids": user_ids,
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
    visibility = _normalized_visibility(getattr(archive, "visibility", None))
    if action == "view":
        return visibility
    return _normalized_action_scope(
        visibility, getattr(archive, f"perm_{action}", SCOPE_INHERIT)
    )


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
    """动作作用域列（含 inherit → 回落到逐行 visibility）→ SQL 条件。

    与 ``_normalized_action_scope`` 同口径：显式动作作用域必须落在该行
    visibility 允许的范围内；历史“动作范围大于可见范围”的脏数据不会在
    列表/查询侧被放大授权，而是按 fail-closed 处理。
    """
    direct = or_(
        and_(action_column == SCOPE_PRIVATE,
             _scope_sql(SCOPE_PRIVATE, uid, dept_id)),
        and_(action_column == SCOPE_DEPT,
             Archive.visibility.in_((SCOPE_DEPT, SCOPE_ALL)),
             _scope_sql(SCOPE_DEPT, uid, dept_id)),
        and_(action_column == SCOPE_ALL,
             Archive.visibility == SCOPE_ALL,
             _scope_sql(SCOPE_ALL, uid, dept_id)),
        and_(action_column == SCOPE_SPECIFIED,
             Archive.visibility == SCOPE_SPECIFIED,
             _scope_sql(SCOPE_SPECIFIED, uid, dept_id)),
        # baseline 动作作用域只保留角色基线（baseline 已在 visible_query
        # 开头加入），不在档案级追加授权；与 private 的实际效果相同。
        and_(action_column == SCOPE_BASELINE, false()),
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
    if hasattr(form, "getlist"):
        depts = _parse_ids(form.getlist("visible_dept_ids"))
        users = _parse_ids(form.getlist("visible_user_ids"))
    else:
        depts = _parse_ids(form.get("visible_dept_ids"))
        users = _parse_ids(form.get("visible_user_ids"))
    if visibility == SCOPE_SPECIFIED:
        if not (depts or users):
            raise ArchiveError("指定范围时请至少选择部门或人员")
    else:
        # 指定部门/人员只在 visibility=specified 时有效，避免切换可见范围后
        # 残留一份“看不见但被动作权限引用”的名单。
        depts = set()
        users = set()
    scopes = {"view": SCOPE_INHERIT}  # 查看范围由 visibility 唯一决定
    allowed = set(allowed_action_scopes(visibility))
    for action in ACTION_UI_ORDER:
        scope = (form.get(f"perm_{action}") or SCOPE_INHERIT).strip()
        if scope == SCOPE_BASELINE:
            scope = SCOPE_PRIVATE
        if scope not in ACTION_SCOPE_VALUES:
            raise ArchiveError(f"{ACTION_LABELS[action]}权限取值不合法")
        if scope not in allowed:
            raise ArchiveError(
                f"{ACTION_LABELS[action]}权限不能大于可见范围"
                "，请选择“同可见范围”或更小的范围"
            )
        scopes[action] = scope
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


def replace_archive_file(aid, file_storage, actor):
    """替换档案的当前文件：保留档案主记录/权限/编号，旧文件入回收站并失效旧下载链接。"""
    archive = get_or_403(aid, actor, "edit")
    if file_storage is None or not (file_storage.filename or "").strip():
        raise ArchiveError("请选择要替换的档案文件")
    old_att = active_attachment(archive)
    try:
        new_att = save_attachment(
            file_storage, BIZ_TYPE, archive.id, getattr(actor, "id", None),
            archive.dept.name if archive.dept is not None else None,
        )
        if new_att is None:
            raise ArchiveError("请选择要替换的档案文件")
        db.session.flush()
        old_name = "—"
        if old_att is not None:
            old_name = old_att.original_name
            # 旧文件一旦被替换，旧分享链接不应再能下载旧内容。
            for share in FileShare.query.filter_by(attachment_id=old_att.id).all():
                share.status = SHARE_STATUS_REVOKED
            soft_delete_attachment(old_att)
        write_log(
            "替换档案文件", "档案", archive.archive_no,
            f"{archive.title} / {old_name} → {new_att.original_name}"
            + ("（原分享链接已失效）" if old_name != "—" else ""),
            operator=user_name(getattr(actor, "id", None)),
        )
        db.session.commit()
    except ArchiveError:
        db.session.rollback()
        raise
    except ValueError as exc:
        db.session.rollback()
        raise ArchiveError(str(exc)) from None
    return archive, new_att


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
