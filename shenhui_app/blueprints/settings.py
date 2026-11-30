"""系统设置：单位信息、提醒窗口、SMTP、目录迁移、备份恢复、操作日志。"""
import shutil
import smtplib
from functools import wraps
from email.message import EmailMessage
from pathlib import Path

from flask import (
    Blueprint, abort, flash, redirect, render_template, request, session, url_for,
)
from flask_login import current_user, login_required

from config import UPLOAD_DIR, RECYCLE_DIR, BACKUP_DIR, DATA_DIR
from decorators import is_super_admin
from extensions import db
from models import Dept, OpLog, get_setting, set_setting
from utils.audit import write_log

bp = Blueprint("settings", __name__)

SETTING_KEYS = [
    "unit_name", "system_name", "remind_w1", "remind_w2", "remind_at",
    "backup_at", "attachment_max_mb", "smtp_host", "smtp_port", "smtp_user",
    "smtp_password", "smtp_use_tls", "mail_mode", "remind_enabled",
    "expiry_categories", "backup_mirror",
    "ai_enabled", "ai_base_url", "ai_api_key", "ai_model", "ai_timeout",
    "ai_max_pages", "ai_ocr_purpose", "ai_ocr_api_key",
    # 只读数据接口：令牌不在此列表，避免被普通保存覆盖（单独走「重新生成」）
    "api_enabled", "api_scope_dept",
]

# 上次 AI 连接测试结果（仅内存，重启即清）：user_id -> result
_AI_TEST_CACHE = {}

# 这些密钥类字段留空表示"不修改"，避免误清空
SECRET_KEYS = {"smtp_password", "ai_api_key", "ai_ocr_api_key"}


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or not is_super_admin():
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


@bp.route("/settings")
@login_required
@admin_required
def settings_page():
    values = {k: get_setting(k, "") for k in SETTING_KEYS}
    # 密钥只暴露"是否已填"，不回显明文
    values["ai_api_key"] = "1" if (get_setting("ai_api_key", "") or "").strip() else ""
    values["ai_ocr_api_key"] = "1" if (get_setting("ai_ocr_api_key", "") or "").strip() else ""
    values["smtp_password"] = "1" if (get_setting("smtp_password", "") or "").strip() else ""
    values["upload_dir"] = get_setting("upload_dir", str(UPLOAD_DIR))
    values["recycle_dir"] = get_setting("recycle_dir", str(RECYCLE_DIR))
    values["backup_dir"] = get_setting("backup_dir", str(BACKUP_DIR))
    # 页面只显示项目内相对路径，避免暴露本机绝对目录名
    root = str(DATA_DIR.parent)
    for key in ("upload_dir", "recycle_dir", "backup_dir"):
        full = str(values[key])
        values[key + "_short"] = full.replace(root + "\\", "").replace(root + "/", "")
    from jobs.backup_job import list_backups

    return render_template(
        "settings.html",
        s=values,
        backups=list_backups()[:30],
        logs=OpLog.query.order_by(OpLog.created_at.desc()).limit(50).all(),
        ai_test=_AI_TEST_CACHE.get(current_user.id),
        api_token=(get_setting("api_token", "") or ""),
        depts=Dept.query.order_by(Dept.sort, Dept.id).all(),
    )


def _valid_hhmm(value):
    try:
        parts = str(value).split(":")
        return 0 <= int(parts[0]) <= 23 and 0 <= int(parts[1]) <= 59
    except (ValueError, IndexError):
        return False


def _sync_schtasks(remind_at, backup_at):
    """把设置里的时间同步到 Windows 计划任务，返回提示文字。"""
    import platform
    import subprocess

    if platform.system() != "Windows":
        return "（非 Windows 环境，计划任务未同步）"
    notes = []
    for task, value in (("金方砖平台-每日提醒", remind_at), ("金方砖平台-每日备份", backup_at)):
        if not _valid_hhmm(value):
            notes.append(f"{task} 时间格式无效（{value}），未更新")
            continue
        try:
            proc = subprocess.run(
                ["schtasks", "/change", "/tn", task, "/st", value],
                capture_output=True, text=True, timeout=15, check=False,
            )
            if proc.returncode == 0:
                notes.append(f"{task} 已更新为 {value}")
            else:
                notes.append(f"{task} 更新失败，请手动改计划任务（需管理员权限）")
        except (OSError, subprocess.SubprocessError):
            notes.append(f"{task} 更新失败，请手动改计划任务（需管理员权限）")
    return "；".join(notes)


@bp.route("/settings/save", methods=["POST"])
@login_required
@admin_required
def save_settings():
    for key in SETTING_KEYS:
        value = request.form.get(key, "")
        if key in SECRET_KEYS and not value:
            continue  # 留空表示不修改
        set_setting(key, value.strip())
    write_log("修改设置", "系统设置", None, "保存系统参数")
    db.session.commit()

    remind_at = request.form.get("remind_at", "09:00").strip()
    backup_at = request.form.get("backup_at", "02:00").strip()
    if not _valid_hhmm(remind_at) or not _valid_hhmm(backup_at):
        flash("提醒/备份时间格式必须为 HH:MM（如 09:00），请检查", "error")
    else:
        flash("设置已保存。" + _sync_schtasks(remind_at, backup_at), "success")
    return redirect(url_for("settings.settings_page"))


@bp.route("/settings/api-token", methods=["POST"])
@login_required
@admin_required
def regenerate_api_token():
    """生成新的只读接口令牌：旧令牌立即失效，需重新发给对接方。"""
    from blueprints.api import generate_token

    set_setting("api_token", generate_token())
    write_log("生成接口令牌", "系统设置", "只读数据接口", "旧令牌立即失效")
    db.session.commit()
    flash("已生成新的接口令牌，旧令牌立即失效，请复制给对接方。", "success")
    return redirect(url_for("settings.settings_page"))


@bp.route("/settings/test-mail", methods=["POST"])
@login_required
@admin_required
def test_mail():
    from jobs.reminder_job import send_mail

    recipient = (request.form.get("recipient") or "").strip()
    if not recipient:
        flash("请填写测试收件人", "error")
        return redirect(url_for("settings.settings_page"))
    ok, message = send_mail("测试邮件", "这是一封来自金方砖综合业务管理平台的测试邮件。", recipient)
    write_log("测试邮件", "系统设置", recipient, message, result="成功" if ok else "失败")
    db.session.commit()
    flash(message, "success" if ok else "error")
    return redirect(url_for("settings.settings_page"))


@bp.route("/settings/test-ai", methods=["POST"])
@login_required
@admin_required
def test_ai():
    """用当前配置发一次最小请求，结果留在页面上（不只是闪一下就没了）。"""
    from utils.ai_ocr import test_connection

    result = test_connection()
    # 结果放进程内缓存：两段诊断含接口原文，塞进 cookie session 会超 4KB 被浏览器丢弃
    _AI_TEST_CACHE[current_user.id] = result
    write_log(
        "测试AI连接", "系统设置", result.get("model") or "AI",
        f"{result.get('url') or '未配置地址'} ｜ {result['message']}",
        result="成功" if result["ok"] else "失败",
    )
    db.session.commit()
    flash(result["message"], "success" if result["ok"] else "error")
    return redirect(url_for("settings.settings_page"))


@bp.route("/settings/migrate", methods=["POST"])
@login_required
@admin_required
def migrate_dir():
    kind = request.form.get("kind", "upload")
    key = "upload_dir" if kind == "upload" else ("recycle_dir" if kind == "recycle" else "backup_dir")
    default = {"upload_dir": UPLOAD_DIR, "recycle_dir": RECYCLE_DIR, "backup_dir": BACKUP_DIR}[key]
    old = Path(get_setting(key, str(default)))
    new = Path((request.form.get("new_dir") or "").strip())
    if not str(new):
        flash("请填写新目录", "error")
        return redirect(url_for("settings.settings_page"))
    if new == old:
        flash("新旧目录相同", "error")
        return redirect(url_for("settings.settings_page"))
    try:
        new.mkdir(parents=True, exist_ok=True)
        copied, mismatch = 0, []
        if old.exists():
            for src in old.rglob("*"):
                if not src.is_file():
                    continue
                dest = new / src.relative_to(old)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                copied += 1
                if dest.stat().st_size != src.stat().st_size:
                    mismatch.append(str(src))
        if mismatch:
            flash(f"迁移校验失败 {len(mismatch)} 个文件，未切换目录", "error")
            return redirect(url_for("settings.settings_page"))
        set_setting(key, str(new))
        write_log("迁移目录", "系统设置", key, f"{old} → {new}，复制 {copied} 个文件，原目录保留")
        db.session.commit()
        flash(f"迁移完成，复制 {copied} 个文件；原目录保留不删除", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"迁移失败：{e}", "error")
    return redirect(url_for("settings.settings_page"))


@bp.route("/settings/backup/run", methods=["POST"])
@login_required
@admin_required
def run_backup():
    from jobs.backup_job import run

    result = run()
    write_log("手动备份", "备份", None, str(result))
    db.session.commit()
    flash(str(result), "success")
    return redirect(url_for("settings.settings_page"))


@bp.route("/settings/backup/<path:name>/restore", methods=["POST"])
@login_required
@admin_required
def restore_backup(name):
    from jobs.backup_job import restore

    ok, message = restore(name)
    write_log("恢复备份", "备份", name, message, result="成功" if ok else "失败")
    db.session.commit()
    flash(message, "success" if ok else "error")
    return redirect(url_for("settings.settings_page"))


@bp.route("/settings/logs")
@login_required
@admin_required
def op_logs():
    logs = OpLog.query.order_by(OpLog.created_at.desc()).limit(300).all()
    return render_template("op_logs.html", logs=logs)
