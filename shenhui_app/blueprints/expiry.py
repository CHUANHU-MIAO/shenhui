"""时效性文件管理：三类档案、到期预警、附件、作废。提醒作业在 jobs/reminder_job.py。"""
import threading
from datetime import date
from pathlib import Path

from flask import (
    Blueprint, abort, current_app, flash, jsonify, redirect, render_template,
    request, send_file, url_for,
)
from flask_login import current_user, login_required

from config import CATEGORY_DEFAULT
from decorators import module_permission
from extensions import db
from models import ExpiryItem, Dept, User, Attachment
from utils.audit import write_log
from utils.people import user_name
from utils.dateutil_cn import parse_cn_date
from utils.scope import apply_scope, get_scoped_or_404
from utils.attachments import (
    save_attachment, save_form_files, attachments_for, save_attachment_from_path,
    resolve_path,
)
from utils import ai_jobs
from services import certificate_ocr_service as cert_svc

bp = Blueprint("expiry", __name__)
PER_PAGE = 20
FORM_FIELDS = [
    "item_no", "name", "category", "issuer", "issue_date", "expiry_date",
    "dept_id", "owner_id", "status", "remark", "apply_note",
]

from domain import expiry as expiry_rules

# 纯规则委托领域层（阶段 4）
is_declare_note = expiry_rules.is_declare_note
ai_apply_ready = expiry_rules.ai_apply_ready


# 建设中页面的示意内容：正式上线时由实时检索结果整段替换
# 示例画的是「这张证书在主管部门申报网站上怎么办」，不是 AI 内部处理步骤。
# {PORTAL} / {NAME} 由模板按档案字段替换，便于不同证照复用同一套示例。
APPLY_PORTAL = "AAAAAA.COM"
APPLY_FLOW = [
    ("打开申报网站",
     "浏览器打开 {PORTAL}，进入「{NAME}」换证 / 年审事项页，核对办理依据、受理窗口与法定申报期限。",
     "已确认申报入口与事项编码"),
    ("登录账号",
     "用企业统一社会信用代码与经办人账号登录（电子营业执照扫码或账号密码），确认本主体具备申报权限。",
     "账号已登录 · 主体已核验"),
    ("在线填报信息",
     "按在线表单填写主体名称、证照编号、发证日期、有效期至及变更项；本档案已有字段自动带入，由经办人逐项核对、修改后暂存。",
     "申报表已填妥并暂存"),
    ("上传附件",
     "上传材料清单中的扫描件，系统自动关联本档案已具备的证照原件与申报说明，缺项提示补传并校验格式与清晰度。",
     "附件齐全 · 格式校验通过"),
    ("提交等待审核",
     "提交申报并记录受理编号，进入主管部门审核；按补正通知修改或领取新证后，回写本档案的有效期与状态。",
     "已受理 · 等待审核结果"),
]

APPLY_MATERIALS = [
    ("证照原件扫描件（正、副本）", "清晰可辨编号、印章与有效期，PDF 或图片均可", "original"),
    ("申报说明 / 情况说明", "本次换证原因、经营品种与范围是否发生变更", "note"),
    ("营业执照复印件", "加盖公章，主体名称须与现证照一致", "todo"),
    ("法定代表人及经办人身份证明", "复印件加盖公章，附授权委托书", "todo"),
    ("安全生产规章制度与应急预案目录", "按现行版本提供，注明修订日期", "todo"),
    ("经营场所产权或租赁证明", "租赁剩余期限应覆盖新证有效期", "todo"),
    ("主管部门申请表", "按检索到的最新表格模板生成，避免沿用旧版", "todo"),
    ("上一周期合规情况说明", "有无行政处罚、事故记录，需负责人签字", "todo"),
]


def next_item_no():
    prefix = "T-"
    rows = ExpiryItem.query.filter(ExpiryItem.item_no.like(prefix + "%")).all()
    nums = []
    for r in rows:
        tail = r.item_no[len(prefix):]
        if tail.isdigit():
            nums.append(int(tail))
    return f"{prefix}{(max(nums) + 1) if nums else 1:04d}"


def form_data():
    data = {k: (request.form.get(k) or "").strip() for k in FORM_FIELDS}
    data["dept_id"] = int(data["dept_id"]) if data["dept_id"].isdigit() else None
    data["owner_id"] = int(data["owner_id"]) if data["owner_id"].isdigit() else None
    data["issue_date"] = parse_cn_date(data["issue_date"])
    data["expiry_date"] = parse_cn_date(data["expiry_date"])
    return data


def categories():
    from models import get_setting

    raw = get_setting("expiry_categories", "")
    return [x.strip() for x in raw.split("|") if x.strip()] or list(CATEGORY_DEFAULT)


def render_form(item=None, data=None):
    data = data or {}
    get = lambda key, default="": data.get(key, getattr(item, key, None) or default)
    return render_template(
        "expiry_form.html",
        item=item,
        form=data,
        get=get,
        categories=categories(),
        users=User.query.filter_by(status="启用").all(),
        depts=Dept.query.filter_by(status="启用").order_by(Dept.sort).all(),
        default_no=next_item_no(),
    )


@bp.route("/expiry")
@login_required
@module_permission("expiry", "view")
def list_expiry():
    q = (request.args.get("q") or "").strip()
    category = (request.args.get("category") or "").strip()
    level = (request.args.get("level") or "").strip()
    dept_id = (request.args.get("dept_id") or "").strip()
    query = apply_scope(
        ExpiryItem.query.filter(ExpiryItem.status != "已作废"), ExpiryItem
    )
    if q:
        # 关键词覆盖：名称、证书/专利号、权利人、发证机构、备注（客户要求"输入即筛"）
        like = f"%{q}%"
        query = query.filter(
            ExpiryItem.name.ilike(like)
            | ExpiryItem.cert_no.ilike(like)
            | ExpiryItem.holder.ilike(like)
            | ExpiryItem.issuer.ilike(like)
            | ExpiryItem.remark.ilike(like)
        )
    if category:
        query = query.filter(ExpiryItem.category == category)
    if dept_id.isdigit():
        query = query.filter(ExpiryItem.dept_id == int(dept_id))
    items = query.order_by(
        ExpiryItem.expiry_date.is_(None), ExpiryItem.expiry_date.asc()
    ).all()
    from collections import Counter

    # 分级数量按"未按级别筛选"的全量统计，避免点进某一级后其余分级显示为 0
    counts = Counter(i.level for i in items)
    if level:
        items = [i for i in items if i.level == level]
    total = len(items)
    page_num = request.args.get("page", 1, type=int) or 1
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page_num = min(max(1, page_num), pages)
    paged = items[(page_num - 1) * PER_PAGE: page_num * PER_PAGE]
    expiry_atts = Attachment.query.filter_by(
        biz_type="expiry", status="active"
    ).all()
    attachment_ids = {a.biz_id for a in expiry_atts}
    ai_ready_ids = {
        i.id for i in paged
        if ai_apply_ready(i, [a for a in expiry_atts if a.biz_id == i.id])
    }
    base_args = {k: v for k, v in request.args.items() if k != "page"}
    return render_template(
        "expiry_list.html",
        items=paged,
        counts=counts,
        total=total,
        page_num=page_num,
        pages=pages,
        base_args=base_args,
        attachment_ids=attachment_ids,
        ai_ready_ids=ai_ready_ids,
        categories=categories(),
        depts=Dept.query.filter_by(status="启用").order_by(Dept.sort).all(),
        filters=request.args.to_dict(),
    )


@bp.route("/expiry/new", methods=["GET", "POST"])
@login_required
@module_permission("expiry", "edit")
def new_item():
    if request.method == "GET":
        return render_form()
    data = form_data()
    if not data["name"]:
        flash("文件名称必填", "error")
        return render_form(data=data)
    if not data["item_no"]:
        data["item_no"] = next_item_no()
    if ExpiryItem.query.filter_by(item_no=data["item_no"]).first():
        flash("编号已存在", "error")
        return render_form(data=data)
    item = ExpiryItem(**data)
    item.status = data["status"] or "有效"
    if not item.owner_id:
        item.owner_id = current_user.id
    if not item.owner_name:
        item.owner_name = user_name(item.owner_id)
    if not item.dept_id:
        item.dept_id = current_user.dept_id
    db.session.add(item)
    db.session.flush()
    n_files, file_errors = save_form_files(
        "expiry", item.id, current_user.id,
        item.dept.name if item.dept else None,
    )
    write_log("登记", "时效文件", item.item_no, item.name)
    db.session.commit()
    flash("登记成功" + (f"，已上传 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("expiry.expiry_detail", iid=item.id))


@bp.route("/expiry/<int:iid>")
@login_required
@module_permission("expiry", "view")
def expiry_detail(iid):
    item = get_scoped_or_404(ExpiryItem, iid)
    attachments = attachments_for("expiry", iid)
    return render_template(
        "expiry_detail.html",
        item=item,
        attachments=attachments,
        ai_ready=ai_apply_ready(item, attachments),
        ocr_eligible=expiry_rules.is_ocr_eligible(item.category, item.name),
    )


@bp.route("/expiry/<int:iid>/ai-apply")
@login_required
@module_permission("expiry", "view")
def ai_apply(iid):
    """时效文件 AI 辅助申报（建设中）：展示规划说明与本档案的申报示例。"""
    item = get_scoped_or_404(ExpiryItem, iid)
    attachments = attachments_for("expiry", iid)
    originals = [a for a in attachments if not is_declare_note(a.original_name)]
    notes = [a for a in attachments if is_declare_note(a.original_name)]
    text_note = (getattr(item, "apply_note", "") or "").strip()
    return render_template(
        "expiry_ai_apply.html",
        item=item,
        attachments=attachments,
        originals=originals,
        notes=notes,
        text_note=text_note,
        has_original=bool(originals),
        has_note=bool(text_note) or bool(notes),
        flow=APPLY_FLOW,
        portal=APPLY_PORTAL,
        flow_total=len(APPLY_FLOW),
        materials=APPLY_MATERIALS,
    )


@bp.route("/expiry/<int:iid>/edit", methods=["GET", "POST"])
@login_required
@module_permission("expiry", "edit")
def edit_item(iid):
    item = get_scoped_or_404(ExpiryItem, iid)
    if request.method == "GET":
        return render_form(item=item)
    data = form_data()
    if not data["name"]:
        flash("文件名称必填", "error")
        return render_form(item=item, data=data)
    for key, value in data.items():
        setattr(item, key, value)
    n_files, file_errors = save_form_files(
        "expiry", iid, current_user.id,
        item.dept.name if item.dept else None,
    )
    write_log("编辑", "时效文件", item.item_no, "修改档案信息")
    db.session.commit()
    flash("已保存" + (f"，新增 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("expiry.expiry_detail", iid=iid))


@bp.route("/expiry/<int:iid>/void", methods=["POST"])
@login_required
@module_permission("expiry", "edit")
def void_item(iid):
    item = get_scoped_or_404(ExpiryItem, iid)
    item.status = "已作废"
    write_log("作废", "时效文件", item.item_no, request.form.get("reason") or "")
    db.session.commit()
    flash("已作废", "success")
    return redirect(url_for("expiry.expiry_detail", iid=iid))


@bp.route("/expiry/<int:iid>/attachment", methods=["POST"])
@login_required
@module_permission("expiry", "edit")
def upload_attachment(iid):
    item = get_scoped_or_404(ExpiryItem, iid)
    try:
        att = save_attachment(
            request.files.get("file"), "expiry", iid, current_user.id,
            item.dept.name if item.dept else None,
        )
        if not att:
            flash("未选择文件", "error")
        else:
            write_log("上传附件", "时效文件", item.item_no, att.original_name)
            db.session.commit()
            flash("附件已上传", "success")
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "error")
    return redirect(url_for("expiry.expiry_detail", iid=iid))


# ---------------------------------------------------------------- 证书/专利 OCR 识别
# 只给证书/专利类档案用；OCR 取文字 + 对话模型抽字段，AI 只建议、人工确认后写库。

def _ocr_eligible_item(iid):
    """取档案，非证书/专利类返回 None（调用方 404）。"""
    item = get_scoped_or_404(ExpiryItem, iid)
    if not expiry_rules.is_ocr_eligible(item.category, item.name):
        return None
    return item


def _run_cert_ocr_job(app, job_id):
    """后台线程：识别证书/专利 → 字段建议写进 ai_jobs，不写业务库。"""
    with app.app_context():
        job = ai_jobs.get(job_id)
        if job is None:
            return
        from utils.ai_ocr import AiError

        def on_stage(stage, message, **meta):
            ai_jobs.update(job_id, stage=stage, message=message, **meta)

        try:
            fields, raw = cert_svc.recognize(
                job["source_path"], filename=job["filename"], on_stage=on_stage,
            )
            ai_jobs.update(
                job_id, stage="done", message="识别完成", progress=100,
                fields=fields, raw=(raw or "")[:2000],
            )
            write_log(
                "AI识别", "时效文件", job.get("biz_no") or "",
                f"{job['filename']} 证书识别完成，待人工核对",
                operator=job["user_name"], ip="本机",
            )
            db.session.commit()
        except AiError as exc:
            ai_jobs.update(job_id, stage="error", message=str(exc), error=str(exc))
            write_log("AI识别失败", "时效文件", job.get("biz_no") or "",
                      f"{job['filename']}：{exc}", result="失败",
                      operator=job["user_name"], ip="本机")
            db.session.commit()
        except Exception as exc:  # noqa: BLE001
            message = f"识别出错：{exc}"
            ai_jobs.update(job_id, stage="error", message=message, error=message)
            db.session.commit()
        finally:
            db.session.remove()


def _render_ocr_page(item=None):
    """证书/专利 OCR 核对页：item 为空即新建模式（列表页入口）。"""
    achat, aocr = ai_ocr_configs()
    cats = categories()
    if "证书" not in cats:
        cats.insert(0, "证书")
    return render_template(
        "expiry_ocr.html",
        item=item,
        attachments=attachments_for("expiry", item.id) if item else [],
        categories=cats,
        ai_status={
            "ready": bool(achat["enabled"] and achat["api_key"] and aocr["api_key"]),
            "enabled": achat["enabled"],
            "chat_key": bool(achat["api_key"]),
            "ocr_key": bool(aocr["api_key"]),
        },
    )


def ai_ocr_configs():
    from utils.ai_ocr import ai_config, ocr_config
    return ai_config(), ocr_config()


@bp.route("/expiry/ai-recognize")
@login_required
@module_permission("expiry", "edit")
def ai_recognize_page():
    """从列表进入：上传证书/专利扫描件，识别后人工核对建档。"""
    return _render_ocr_page()


@bp.route("/expiry/<int:iid>/ocr")
@login_required
@module_permission("expiry", "view")
def ocr_page(iid):
    """从档案详情进入：选择附件 → 识别 → 人工核对回填。"""
    item = _ocr_eligible_item(iid)
    if item is None:
        abort(404)
    return _render_ocr_page(item)


@bp.route("/expiry/ai-recognize/start", methods=["POST"])
@login_required
@module_permission("expiry", "edit")
def ai_recognize_start():
    """新建模式：识别上传的证书/专利文件，不关联已有档案。"""
    return _start_ocr_job()


@bp.route("/expiry/<int:iid>/ocr/start", methods=["POST"])
@login_required
@module_permission("expiry", "edit")
def ocr_start(iid):
    """回填模式：识别已有档案的附件或新上传文件。"""
    return _start_ocr_job(iid)


def _start_ocr_job(iid=None):
    from utils.ai_ocr import AiError, preview_kind, store_temp_file

    item = _ocr_eligible_item(iid) if iid else None
    if not cert_svc.is_ready():
        return jsonify(ok=False, error="AI 识别未就绪，请让超级管理员在系统设置中配置 OCR 与对话 API。")

    temp_path = None
    aid = request.form.get("aid", type=int)
    if aid:
        if item is None:
            return jsonify(ok=False, error="缺少档案信息，请从档案详情进入。")
        att = db.session.get(Attachment, aid)
        if (att is None or att.biz_type != "expiry" or att.biz_id != iid
                or att.status != "active"):
            return jsonify(ok=False, error="附件不存在或已作废，请重新选择。")
        source_path = resolve_path(att)
        filename = att.original_name
        mime = att.mime or ""
    else:
        file = request.files.get("file")
        if not file or not file.filename:
            return jsonify(ok=False, error="请选择证书/专利文件。")
        try:
            temp_path, filename = store_temp_file(file)
        except AiError as exc:
            return jsonify(ok=False, error=str(exc))
        source_path = temp_path
        mime = file.mimetype or ""

    job_id = ai_jobs.create(
        user_id=current_user.id,
        user_name=current_user.real_name or current_user.username,
        cid=iid, aid=aid, temp_path=temp_path, source_path=str(source_path),
        filename=filename, mime=mime, preview_kind=preview_kind(filename),
        biz_no=item.item_no if item else "",
    )
    app = current_app._get_current_object()
    threading.Thread(target=_run_cert_ocr_job, args=(app, job_id), daemon=True).start()
    return jsonify(
        ok=True, job_id=job_id, filename=filename,
        status_url=url_for("expiry.ocr_status", job_id=job_id),
        discard_url=url_for("expiry.ocr_discard", job_id=job_id),
    )


@bp.route("/expiry/ocr/status/<job_id>")
@login_required
def ocr_status(job_id):
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id:
        abort(404)
    payload = {
        "stage": job["stage"], "message": job["message"], "progress": job["progress"],
        "pages": job["pages"], "elapsed": job["elapsed"], "error": job["error"],
        "filename": job["filename"], "preview_kind": job["preview_kind"],
    }
    if job["stage"] == "done":
        payload.update(fields=job["fields"])
    return jsonify(ok=True, **payload)


@bp.route("/expiry/ocr/discard/<job_id>", methods=["POST"])
@login_required
@module_permission("expiry", "edit")
def ocr_discard(job_id):
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id:
        abort(404)
    ai_jobs.remove(job_id)
    return jsonify(ok=True)


@bp.route("/expiry/ocr/apply/<job_id>", methods=["POST"])
@login_required
@module_permission("expiry", "edit")
def ocr_apply(job_id):
    """人工核对后的字段写库：新建或更新时效档案，AI 不直接写业务库。"""
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id:
        abort(404)
    new_mode = not job["cid"]
    back = (url_for("expiry.ai_recognize_page") if new_mode
            else url_for("expiry.ocr_page", iid=job["cid"]))
    if job["stage"] != "done":
        flash("识别尚未完成，请稍候。", "error")
        return redirect(back)

    name = (request.form.get("name") or "").strip()
    if not name:
        flash("证书名称必填", "error")
        return redirect(back)

    if new_mode:
        item = ExpiryItem(
            item_no=next_item_no(), name=name,
            category=(request.form.get("category") or "").strip() or "证书",
            status="有效", dept_id=current_user.dept_id,
            owner_id=current_user.id, owner_name=user_name(current_user.id),
        )
        db.session.add(item)
        db.session.flush()
    else:
        item = get_scoped_or_404(ExpiryItem, job["cid"])
    item.name = name
    item.cert_no = (request.form.get("cert_no") or "").strip() or None
    item.holder = (request.form.get("holder") or "").strip() or None
    item.issuer = (request.form.get("issuer") or "").strip() or None
    item.issue_date = parse_cn_date(request.form.get("issue_date") or "")
    item.expiry_date = parse_cn_date(request.form.get("expiry_date") or "")
    note = (request.form.get("remark") or "").strip()
    if note:
        item.apply_note = note

    if job["temp_path"]:
        try:
            att = save_attachment_from_path(
                job["temp_path"], job["filename"], job["mime"], "expiry", item.id,
                current_user.id, item.dept.name if item.dept else None,
            )
            if att:
                write_log("上传附件", "时效文件", item.item_no, att.original_name)
        except ValueError as exc:
            db.session.rollback()
            flash(f"附件保存失败：{exc}", "error")
            return redirect(url_for("expiry.expiry_detail", iid=item.id))

    write_log("AI录入", "时效文件", item.item_no, f"{job['filename']} 人工核对后保存")
    db.session.commit()
    ai_jobs.remove(job_id)
    flash("证书信息已建档" if new_mode else "证书信息已保存", "success")
    return redirect(url_for("expiry.expiry_detail", iid=item.id))
