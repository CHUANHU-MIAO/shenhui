"""附件存储：业务数据入库，实体文件按 部门/年度/分类 入盘。目录可在系统设置中迁移。"""
import re
import uuid
from datetime import date
from pathlib import Path

from flask import abort, send_file

from config import ALLOWED_EXTENSIONS
from config import UPLOAD_DIR as DEFAULT_UPLOAD_DIR, RECYCLE_DIR as DEFAULT_RECYCLE_DIR
from extensions import db
from models import Attachment, get_setting
from utils.people import user_name

CATEGORY_FOLDER = {
    "contract": "合同文件",
    "expiry": "资质证照",
    "customer": "客户资料",
    "followup": "客户跟进",
    "contribution": "贡献文件",
    "archive": "档案文件",
}


def get_upload_dir():
    custom = (get_setting("upload_dir", "") or "").strip()
    return Path(custom) if custom else DEFAULT_UPLOAD_DIR


def get_recycle_dir():
    custom = (get_setting("recycle_dir", "") or "").strip()
    return Path(custom) if custom else DEFAULT_RECYCLE_DIR


def clean_filename(filename):
    """保留中文的显示文件名：去掉路径与非法字符，不做 ASCII 化。

    不能用 werkzeug.secure_filename —— 它会把中文整段删掉，
    「合同扫描件.pdf」会变成「pdf」，台账里就只剩个扩展名。
    实体文件落盘用 uuid 命名，所以这里不需要为安全牺牲可读性。
    """
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = re.sub(r'[\x00-\x1f<>:"|?*]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:180] or "未命名文件"


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def max_size_bytes():
    try:
        mb = int(get_setting("attachment_max_mb", "20"))
    except (TypeError, ValueError):
        mb = 20
    return mb * 1024 * 1024


def _save_bytes(content, original, mime, biz_type, biz_id, uploader_id, dept_name):
    if not allowed_file(original):
        raise ValueError("文件类型不允许上传（支持 PDF / 图片 / Word / PPT / Excel / 压缩包）")
    if not content:
        raise ValueError("文件内容为空，请重新选择")
    if len(content) > max_size_bytes():
        raise ValueError(f"文件大小 {len(content) / 1024 / 1024:.1f}MB 超过上限 {max_size_bytes() // 1024 // 1024}MB")

    ext = original.rsplit(".", 1)[1].lower()
    dept = (dept_name or "综合部").strip() or "综合部"
    folder = CATEGORY_FOLDER.get(biz_type, "其他")
    rel = Path(dept) / f"{date.today().year}年度" / folder / f"{uuid.uuid4().hex}.{ext}"
    target = get_upload_dir() / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)

    att = Attachment(
        biz_type=biz_type,
        biz_id=biz_id,
        original_name=original,
        storage_path=str(rel).replace("\\", "/"),
        size=len(content),
        mime=mime or "",
        uploader_id=uploader_id,
        uploader_name=user_name(uploader_id),
    )
    db.session.add(att)
    return att


def save_attachment(file_storage, biz_type, biz_id, uploader_id=None, dept_name=None):
    if not file_storage or not file_storage.filename:
        return None
    return _save_bytes(
        file_storage.read(), clean_filename(file_storage.filename),
        file_storage.mimetype or "", biz_type, biz_id, uploader_id, dept_name,
    )


def save_attachment_from_path(src_path, original_name, mime, biz_type, biz_id,
                              uploader_id=None, dept_name=None):
    """把 AI 识别用的临时文件转成正式附件（保存成功后再删临时文件）。"""
    original = clean_filename(original_name)
    return _save_bytes(
        Path(src_path).read_bytes(), original, mime or "",
        biz_type, biz_id, uploader_id, dept_name,
    )


def save_form_files(biz_type, biz_id, uploader_id=None, dept_name=None):
    """保存登记/编辑表单里 name="files" 的多文件上传。

    返回 (成功数量, 错误信息列表)。调用方负责最后 db.session.commit()；
    单个文件类型/大小不合规只记错误，不影响其余文件与主记录保存。
    """
    from flask import request

    saved, errors = 0, []
    for f in request.files.getlist("files"):
        if not f or not f.filename:
            continue
        try:
            att = save_attachment(f, biz_type, biz_id, uploader_id, dept_name)
            if att is not None:
                saved += 1
        except ValueError as e:
            errors.append(f"{f.filename}：{e}")
    return saved, errors


def resolve_path(attachment):
    base = get_upload_dir().resolve()
    target = (base / attachment.storage_path).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        abort(400, "附件路径非法")
    return target


def download_attachment(attachment):
    path = resolve_path(attachment)
    if not path.exists():
        abort(404, "附件文件不存在")
    return send_file(path, as_attachment=True, download_name=attachment.original_name)


def preview_attachment(attachment):
    path = resolve_path(attachment)
    if not path.exists():
        abort(404, "附件文件不存在")
    return send_file(path, as_attachment=False, download_name=attachment.original_name)


def soft_delete_attachment(attachment):
    """作废附件：移入回收站，数据库标记 deleted，不物理删除。"""
    path = resolve_path(attachment)
    if path.exists():
        dest = get_recycle_dir() / f"{uuid.uuid4().hex}_{path.name}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        path.replace(dest)
    attachment.status = "deleted"


def attachments_for(biz_type, biz_id):
    return (
        Attachment.query.filter_by(
            biz_type=biz_type, biz_id=biz_id, status="active"
        ).order_by(Attachment.created_at.desc()).all()
    )
