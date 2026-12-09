"""系统设置：拆成邮件 / AI / 数据接口 / 基础 / 最近操作五个二级页。

规则：
- 每个页面只提交自己的字段；保存时按 section 白名单取字段，避免空表单清掉别的配置。
- 密钥类字段留空表示"不修改"，页面只显示"是否已保存"，不回显明文。
"""
import json
import shutil
from functools import wraps
from pathlib import Path

from flask import (
    Blueprint, abort, flash, redirect, render_template, request, url_for,
)
from flask_login import current_user, login_required

from config import UPLOAD_DIR, RECYCLE_DIR, BACKUP_DIR, DATA_DIR
from decorators import is_super_admin
from extensions import db
from models import Dept, OpLog, get_setting, set_setting
from utils.audit import write_log

bp = Blueprint("settings", __name__)

# 钉钉审批表单默认字段映射（钉钉 label → 本系统字段），页面可覆盖
DEFAULT_FIELD_MAP = {
    "样品名称": "sample_name",
    "快递单号": "tracking_no",
    "收件人": "receiver",
    "收件地址": "address",
    "邮寄日期": "mail_date",
}

# 每个二级页只认自己的字段；没出现在表单里的字段一律不动
SECTION_KEYS = {
    "mail": [
        "smtp_host", "smtp_port", "smtp_user", "smtp_password", "smtp_security",
        "mail_mode", "remind_enabled", "remind_w1", "remind_w2", "remind_at",
        # 一期默认 0：通知只发站内待办；开启后 CRM 事件才生成邮件副本
        "notification_email_enabled",
    ],
    "ai": [
        "ai_enabled", "ai_ocr_url", "ai_ocr_api_key", "ai_ocr_purpose", "ai_ocr_timeout",
        "ai_base_url", "ai_api_key", "ai_model", "ai_temperature", "ai_max_tokens",
        "ai_reasoning_effort", "ai_timeout", "ai_max_pages",
    ],
    "api": ["api_enabled", "api_scope_dept"],
    "basic": [
        "unit_name", "system_name", "attachment_max_mb", "expiry_categories",
        "backup_at", "backup_mirror",
    ],
    "crm": [
        "crm_enabled", "crm_sales_depts", "crm_stale_days",
        # V1.3 表 4-3：阶段默认停留期限（线索 90 / 意向 180 / 成交复购 180，可配置）
        "crm_stage_lead_days", "crm_stage_intent_days", "crm_stage_deal_days",
        # V1.3 §5.4：复核「延长跟进」单次最长天数（默认 180）
        "crm_recycle_extend_max_days",
        # D58：健康度「跟进频次」统计窗口（默认 90，原先硬编码）
        "crm_followup_recent_days",
        # V1.3 §7.3：查重规则参数（阈值、是否阻断、后缀清单）可在配置中调整
        "crm_dup_name_suffixes", "crm_dup_strip_brackets",
        "crm_dup_block_name", "crm_dup_block_tax_no",
        "crm_dup_block_pool_deleted", "crm_dup_address_threshold",
        "crm_dup_scan_limit", "crm_dup_relation_note_required",
        # V1.3 R7-6：单个客户有效关联上限（默认 20 条，可配置）
        "crm_relation_max",
        # V1.3 表 8-2 / C3：看板统计窗口（原先硬编码在 services/crm_stats_service，
        # 违反 AGENTS §2.7）。本期窗口默认 30 天；认领后成交窗口默认空 = 不限。
        "crm_stats_period_days", "crm_claim_deal_window_days",
        # V1.3 表 2-2 / F1-6 / Q-export：导出字段白名单（默认 12 列，
        # 默认排除联系人手机与税号；可配置，不硬编码在页面里）
        "crm_export_fields",
    ],
    "dingtalk": [
        "dingtalk_app_key", "dingtalk_app_secret", "dingtalk_corp_id",
        "dingtalk_root_dept", "dingtalk_sample_process_code",
        "dingtalk_form_field_map", "dingtalk_sync_enabled",
    ],
}

SECTION_TITLES = {
    "mail": "邮件设置",
    "ai": "AI 设置",
    "api": "数据接口设置",
    "crm": "客户维护设置",
    "dingtalk": "钉钉集成设置",
    "basic": "基础设置",
    "logs": "最近操作",
}

# 健康度参数键（V1.3 §12.4 / D58）：不进 system_settings 表，而是写 ``health_rule_config``。
# 在 save_settings() 的 crm 分区里单独处理，其余分区一律不碰（避免交叉清空）。
HEALTH_CONFIG_KEYS = (
    "health_weight_followup_freq", "health_weight_stale_days",
    "health_weight_stage", "health_weight_deal",
    "health_followup_target", "health_deal_window_days",
    "health_stale_full_days", "health_stale_half_days", "health_stale_zero_days",
    "health_level_healthy", "health_level_attention", "health_level_warning",
)

# 上次 AI 连接测试结果（仅内存，重启即清）：user_id -> result
_AI_TEST_CACHE = {}

# 这些密钥类字段留空表示"不修改"，避免误清空
SECRET_KEYS = {"smtp_password", "ai_api_key", "ai_ocr_api_key", "dingtalk_app_secret"}

# 看板统计窗口：只接受**正整数**或留空（V1.3 表 8-2 / C3，AGENTS §2.7）。
# 留空语义不同：本期窗口留空 = 回基线默认 30 天；成交窗口留空 = 不限时间窗。
CRM_STATS_INT_KEYS = {
    "crm_stats_period_days": "看板「本期」窗口",
    "crm_claim_deal_window_days": "认领后成交窗口",
}


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or not is_super_admin():
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


def _settings_values():
    values = {k: get_setting(k, "") for k in
              set().union(*SECTION_KEYS.values())}
    # 密钥只暴露"是否已填"，不回显明文
    for key in SECRET_KEYS:
        values[key] = "1" if (values.get(key) or "").strip() else ""
    values["upload_dir"] = get_setting("upload_dir", str(UPLOAD_DIR))
    values["recycle_dir"] = get_setting("recycle_dir", str(RECYCLE_DIR))
    values["backup_dir"] = get_setting("backup_dir", str(BACKUP_DIR))
    # 页面只显示项目内相对路径，避免暴露本机绝对目录名
    root = str(DATA_DIR.parent)
    for key in ("upload_dir", "recycle_dir", "backup_dir"):
        full = str(values[key])
        values[key + "_short"] = full.replace(root + "\\", "").replace(root + "/", "")
    return values


def _dingtalk_stats():
    """钉钉集成状态：各任务最后成功时间、最近日志、已入库条数。"""
    from models import SampleMail, SyncCheckpoint, SyncLog

    jobs = ("组织-部门", "组织-成员", "审批-历史补数", "审批-增量")
    checkpoints = {
        c.job: c.last_success_at
        for c in SyncCheckpoint.query.filter_by(source="dingtalk").all()
    }
    return {
        "dt_last": {job: checkpoints.get(job) for job in jobs},
        "dt_logs": SyncLog.query.filter_by(source="dingtalk").order_by(
            SyncLog.created_at.desc()).limit(15).all(),
        "dt_mail_count": SampleMail.query.count(),
        "dt_field_map": get_setting("dingtalk_form_field_map", "")
        or json.dumps(DEFAULT_FIELD_MAP, ensure_ascii=False, indent=2),
    }


def _crm_dup_values():
    """查重规则参数的当前生效值（未配置时回填默认值）。

    默认值一律从 ``domain.masterdata`` / ``utils.customer_duplicate`` 取，
    模板里不复制规则常量（AGENTS §2.7：规则不得硬编码在页面）。
    """
    from domain.masterdata import (DEFAULT_NAME_SUFFIXES,
                                   DEFAULT_STRIP_BRACKETS,
                                   NAME_STRIP_BRACKETS_SETTING,
                                   NAME_SUFFIXES_SETTING)
    from utils import customer_duplicate as duplicate

    return {
        "name_suffixes": get_setting(
            NAME_SUFFIXES_SETTING, ",".join(DEFAULT_NAME_SUFFIXES)),
        "strip_brackets": get_setting(
            NAME_STRIP_BRACKETS_SETTING, "1" if DEFAULT_STRIP_BRACKETS else "0"),
        "block_name": get_setting(duplicate.SETTING_BLOCK_NAME, "1"),
        "block_tax_no": get_setting(duplicate.SETTING_BLOCK_TAX_NO, "1"),
        "block_pool_deleted": get_setting(
            duplicate.SETTING_BLOCK_POOL_DELETED, "1"),
        "address_threshold": get_setting(
            duplicate.SETTING_ADDRESS_THRESHOLD,
            f"{duplicate.DEFAULT_ADDRESS_THRESHOLD:.2f}"),
        "scan_limit": get_setting(
            duplicate.SETTING_SCAN_LIMIT, str(duplicate.DEFAULT_SCAN_LIMIT)),
        "relation_note_required": get_setting(
            duplicate.SETTING_RELATION_NOTE_REQUIRED, "1"),
    }


def _crm_relation_values():
    """关联关系（V1.3 §13）参数的默认值。

    默认值从服务层常量取，模板里不复制规则数字（AGENTS §2.7 / R7-6）。
    """
    from services.customer_relation_service import (DEFAULT_MAX_ACTIVE_RELATIONS,
                                                    MAX_DESC_LEN)

    return {
        "max_default": DEFAULT_MAX_ACTIVE_RELATIONS,
        "desc_max": MAX_DESC_LEN,
    }


def _crm_deadline_values():
    """阶段期限 / 停滞阈值 / 延期上限的当前生效值（默认值同源，模板不写数字）。

    统一由 ``services.recycle_service.settings_snapshot()`` 提供：它就是回收候选
    与看板读取配置的同一入口，避免设置页与实际判定口径漂移（AGENTS §2.7）。
    """
    from services import recycle_service

    return recycle_service.settings_snapshot()


def _crm_stats_values():
    """看板统计窗口的当前生效值 + 基线默认（V1.3 表 8-2 / C3，AGENTS §2.7）。

    默认值从 ``services.crm_stats_service`` 取：设置页只渲染，不复制数字，
    避免「页面显示一套、看板实际另一套」。
    """
    from services import crm_stats_service as board_stats

    return {
        "period_default": board_stats.DEFAULT_PERIOD_DAYS,
        "period_days": board_stats.crm_stats_period_days(),
        "deal_window_days": board_stats.crm_claim_deal_window_days(),
    }


def _crm_export_values():
    """导出字段白名单的当前生效值（V1.3 表 2-2 / F1-6 / Q-export）。

    目录、默认值、敏感字段清单全部来自 ``utils.customer_excel``：页面不复制
    字段名与列数，避免「设置页显示 12 列、导出实际 11 列」这种漂移（AGENTS §2.7）。
    """
    from utils import customer_excel

    keys = customer_excel.export_field_keys()
    return {
        "catalog": customer_excel.export_field_catalog(),
        # 键名避开 "keys"：Jinja 里 `export_fields.keys` 会命中 dict.keys 方法
        "labels": [customer_excel.EXPORT_HEADER_BY_KEY[key] for key in keys],
        "selected": set(keys),
        "default_count": len(customer_excel.DEFAULT_EXPORT_FIELD_KEYS),
        "sensitive": set(customer_excel.EXPORT_SENSITIVE_FIELDS),
    }


def _crm_health_values():
    """健康度维度/权重/阈值/分级的当前生效值 + 维度元数据（V1.3 §12.4 / D58）。

    默认值与键名全部来自 ``services.customer_health_service``：设置页只渲染，
    不复制任何数字，避免「页面显示一套、评分实际另一套」（AGENTS §2.7）。
    """
    from services import customer_health_service as health

    return health.snapshot()


def _crm_segment_values():
    """部门业务板块（国内/国外）的当前值：只列 ``dept_type='sales'`` 的部门。

    C1 / 施工单 0010：板块挂在部门上，只有销售部门可打标签。取值清单来自
    ``models.SEGMENT_*``（页面不复制字面量），未打标签的部门显示兜底值「未分类」。
    """
    from models import SEGMENT_VALUES, normalize_segment

    rows = (
        Dept.query.filter(Dept.dept_type == "sales")
        .order_by(Dept.sort, Dept.id)
        .all()
    )
    return {
        "choices": SEGMENT_VALUES,
        "rows": [
            {"id": d.id, "name": d.name, "segment": normalize_segment(d.segment)}
            for d in rows
        ],
    }


def _save_dept_segments():
    """保存部门板块标签：只认销售部门、只认字典取值，每次变更写 ``op_logs``。

    C1 / 施工单 0010 §二.3：板块维护入口 + 参数修改留痕（AGENTS §2.6）。

    改标签时**同事务**把该部门名下私有客户的 ``segment`` 一起同步
    （``customer_service.sync_dept_customers_segment``）：迁移那一刻还没有部门打过
    标签，历史私有客户只能在这一刻被补齐，否则永远停在「未分类」。公共池/锁定
    客户的 ``dept_id`` 已清空，按施工单「不猜」保持原值（待确认项 3）。
    """
    from models import SEGMENT_VALUES, normalize_segment
    from services import customer_service

    changed = 0
    for dept in Dept.query.filter(Dept.dept_type == "sales").all():
        field = f"segment_{dept.id}"
        if field not in request.form:
            continue  # 本页没提交该部门：保持原值（不误清）
        raw = (request.form.get(field) or "").strip()
        if raw not in SEGMENT_VALUES:
            flash(f"部门「{dept.name}」的板块取值「{raw}」不合法，该项未保存。", "error")
            continue
        new_value = normalize_segment(raw)
        old_value = normalize_segment(dept.segment)
        if new_value == old_value:
            continue
        dept.segment = new_value
        synced = customer_service.sync_dept_customers_segment(dept)
        write_log("部门板块", "部门", dept.name,
                  f"{old_value} → {new_value}（该部门私有客户同步 {synced} 家）")
        changed += 1
    if changed:
        flash(f"已更新 {changed} 个销售部门的业务板块，私有客户板块已同步。", "success")
    return changed


def _render_settings(tab):
    from jobs.backup_job import list_backups

    extra = _dingtalk_stats() if tab == "dingtalk" else {}
    if tab == "crm":
        extra["dup"] = _crm_dup_values()
        extra["relation"] = _crm_relation_values()
        extra["deadline"] = _crm_deadline_values()
        extra["export_fields"] = _crm_export_values()
        extra["health"] = _crm_health_values()
        extra["board_stats"] = _crm_stats_values()
        extra["segments"] = _crm_segment_values()
    return render_template(
        f"settings_{tab}.html",
        s=_settings_values(),
        active_tab=tab,
        title=SECTION_TITLES[tab],
        backups=list_backups()[:30],
        logs=OpLog.query.order_by(OpLog.created_at.desc()).limit(50).all(),
        ai_test=_AI_TEST_CACHE.get(current_user.id) if tab == "ai" else None,
        api_token=(get_setting("api_token", "") or ""),
        depts=Dept.query.order_by(Dept.sort, Dept.id).all(),
        **extra,
    )


@bp.route("/settings")
@bp.route("/settings/mail")
@login_required
@admin_required
def settings_page():
    return _render_settings("mail")


@bp.route("/settings/ai")
@login_required
@admin_required
def ai_settings():
    return _render_settings("ai")


@bp.route("/settings/api")
@login_required
@admin_required
def api_settings():
    return _render_settings("api")


@bp.route("/settings/basic")
@login_required
@admin_required
def basic_settings():
    return _render_settings("basic")


@bp.route("/settings/crm")
@login_required
@admin_required
def crm_settings():
    return _render_settings("crm")


@bp.route("/settings/dingtalk")
@login_required
@admin_required
def dingtalk_settings():
    return _render_settings("dingtalk")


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
    for task, value in (("申辉精化平台-每日提醒", remind_at), ("申辉精化平台-每日备份", backup_at)):
        if not value:
            continue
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
    section = (request.form.get("section") or "mail").strip()
    if section not in SECTION_KEYS:
        abort(400)
    for key in SECTION_KEYS[section]:
        # 复选框组：不勾选时表单里没有这个键，但语义是"清空"，不能沿用旧值
        if section == "crm" and key == "crm_sales_depts":
            ids = [x.strip() for x in request.form.getlist(key) if x.strip().isdigit()]
            set_setting(key, ",".join(ids))
            continue
        # 导出字段白名单同样是复选框组，但语义是"回落默认"而不是"清空"：
        # 一列都不导没有意义，空值 = 用默认 12 列（口径见 utils.customer_excel）。
        if section == "crm" and key == "crm_export_fields":
            from utils import customer_excel

            picked = [item.strip() for item in request.form.getlist(key) if item.strip()]
            valid = [k for k in customer_excel.EXPORT_FIELD_KEYS if k in picked]
            if not valid:
                set_setting(key, "")
                flash("未勾选任何导出字段，已回落默认白名单。", "error")
            else:
                set_setting(key, ",".join(valid))
                if len(valid) != len(picked):
                    flash("导出字段白名单含未知列名，已按已知字段保存。", "error")
            continue
        if key not in request.form:
            continue  # 其他页面的字段不在这次提交里，绝不能清掉
        value = request.form.get(key, "")
        if key in SECRET_KEYS and not value:
            continue
        # 看板统计窗口：只收正整数，留空按各自语义回落（不写非法值进库）
        if section == "crm" and key in CRM_STATS_INT_KEYS:
            raw = value.strip()
            if raw and not (raw.isdigit() and int(raw) > 0):
                flash(f"{CRM_STATS_INT_KEYS[key]}必须为正整数（留空表示用默认值），"
                      "本次未保存该项。", "error")
                continue
            set_setting(key, raw)
            continue
        # 字段映射必须是合法 JSON 对象，写错了不覆盖原配置
        if key == "dingtalk_form_field_map" and value.strip():
            try:
                if not isinstance(json.loads(value), dict):
                    raise ValueError
            except (ValueError, TypeError):
                flash("字段映射不是合法的 JSON 对象，本次未保存该项。", "error")
                continue
        set_setting(key, value.strip())

    # 健康度参数（V1.3 §12.4 / D58）不进 system_settings，写 health_rule_config：
    # 与 SECTION_KEYS 分开处理，避免把配置写错表；表里没有的字段保持原值不动。
    if section == "crm":
        from services import customer_health_service as health

        payload = {k: request.form.get(k) for k in HEALTH_CONFIG_KEYS
                   if k in request.form}
        if health.save_health_config(payload, updated_by=current_user.id):
            flash("健康度参数已更新（改完即生效，无需改代码）。", "success")
        # 部门业务板块（C1 / 施工单 0010）：按部门逐项写 dept.segment + op_logs；
        # 与上面的 system_settings 分开处理，避免混进 SECTION_KEYS 被空值清掉。
        _save_dept_segments()

    # 老库兼容：加密方式同步回 smtp_use_tls（老作业只读这个键）
    if "smtp_security" in request.form:
        set_setting("smtp_use_tls", "1" if request.form["smtp_security"] == "starttls" else "0")

    write_log("修改设置", "系统设置", SECTION_TITLES[section], f"保存{SECTION_TITLES[section]}")
    db.session.commit()

    notes = []
    for key, label in (("remind_at", "提醒时间"), ("backup_at", "备份时间")):
        if key in request.form and not _valid_hhmm(request.form[key]):
            notes.append(f"{label}格式必须为 HH:MM（如 09:00）")
    if notes:
        flash("；".join(notes) + "，请检查", "error")
    else:
        synced = []
        if "remind_at" in request.form:
            synced.append(_sync_schtasks(request.form["remind_at"], ""))
        if "backup_at" in request.form:
            synced.append(_sync_schtasks("", request.form["backup_at"]))
        flash("设置已保存。" + ("；".join(s for s in synced if s) if synced else ""), "success")
    return redirect(url_for(f"settings.{section}_settings" if section != "mail" else "settings.settings_page"))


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
    return redirect(url_for("settings.api_settings"))


@bp.route("/settings/test-mail", methods=["POST"])
@login_required
@admin_required
def test_mail():
    from jobs.reminder_job import send_mail

    recipient = (request.form.get("recipient") or "").strip()
    if not recipient:
        flash("请填写测试收件人", "error")
        return redirect(url_for("settings.settings_page"))
    ok, message = send_mail("测试邮件", "这是一封来自申辉精化综合业务管理平台的测试邮件。", recipient)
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
        f"{result.get('ocr_url') or result.get('url') or '未配置地址'} ｜ {result['message']}",
        result="成功" if result["ok"] else "失败",
    )
    db.session.commit()
    flash(result["message"], "success" if result["ok"] else "error")
    return redirect(url_for("settings.ai_settings"))


@bp.route("/settings/dingtalk/test", methods=["POST"])
@login_required
@admin_required
def test_dingtalk():
    """只验证凭证能不能换到 token，不取任何业务数据。"""
    from services import dingtalk_client

    try:
        token = dingtalk_client.TOKENS.get(force=True)
        message, ok = ("凭证校验通过，已成功获取访问令牌。", True)
    except Exception as exc:  # 网络/凭证错误统一提示，不把密钥写进日志
        message, ok = (f"校验失败：{type(exc).__name__} {str(exc)[:160]}", False)
    write_log("测试钉钉连接", "系统设置", "钉钉集成", message, result="成功" if ok else "失败")
    db.session.commit()
    flash(message, "success" if ok else "error")
    return redirect(url_for("settings.dingtalk_settings"))


@bp.route("/settings/dingtalk/sync", methods=["POST"])
@login_required
@admin_required
def run_dingtalk_sync():
    """手动触发一次同步（部署上仍以 systemd timer / CLI 为主）。"""
    from services import dingtalk_sync_service as sync_svc

    what = (request.form.get("what") or "").strip()
    handlers = {
        "org": ("组织架构", lambda: (sync_svc.sync_departments(), sync_svc.sync_members())),
        "history": ("审批历史补数", lambda: sync_svc.sync_approval_history()),
        "incremental": ("审批增量", lambda: sync_svc.sync_approval_incremental()),
    }
    if what not in handlers:
        abort(400)
    label, fn = handlers[what]
    try:
        fn()
        message, ok = (f"{label}同步完成，结果见下方同步日志。", True)
    except Exception as exc:
        message, ok = (f"{label}同步失败：{type(exc).__name__} {str(exc)[:160]}", False)
    write_log("手动同步", "系统设置", label, message, result="成功" if ok else "失败")
    db.session.commit()
    flash(message, "success" if ok else "error")
    return redirect(url_for("settings.dingtalk_settings"))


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
        return redirect(url_for("settings.basic_settings"))
    if new == old:
        flash("新旧目录相同", "error")
        return redirect(url_for("settings.basic_settings"))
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
            return redirect(url_for("settings.basic_settings"))
        set_setting(key, str(new))
        write_log("迁移目录", "系统设置", key, f"{old} → {new}，复制 {copied} 个文件，原目录保留")
        db.session.commit()
        flash(f"迁移完成，复制 {copied} 个文件；原目录保留不删除", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"迁移失败：{e}", "error")
    return redirect(url_for("settings.basic_settings"))


@bp.route("/settings/backup/run", methods=["POST"])
@login_required
@admin_required
def run_backup():
    from jobs.backup_job import run

    result = run()
    write_log("手动备份", "备份", None, str(result))
    db.session.commit()
    flash(str(result), "success")
    return redirect(url_for("settings.basic_settings"))


@bp.route("/settings/backup/<path:name>/restore", methods=["POST"])
@login_required
@admin_required
def restore_backup(name):
    from jobs.backup_job import restore

    ok, message = restore(name)
    write_log("恢复备份", "备份", name, message, result="成功" if ok else "失败")
    db.session.commit()
    flash(message, "success" if ok else "error")
    return redirect(url_for("settings.basic_settings"))


@bp.route("/settings/logs")
@login_required
@admin_required
def op_logs():
    logs = OpLog.query.order_by(OpLog.created_at.desc()).limit(300).all()
    return render_template(
        "op_logs.html", logs=logs, active_tab="logs", title=SECTION_TITLES["logs"],
    )
