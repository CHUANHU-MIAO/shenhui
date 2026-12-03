"""CRM 客户资产流转表现层：公共池、认领审批、移交/释放、进展看板、离职交接。

业务规则在 services/customer_transfer_service.py、services/customer_health_service.py，
可见性在 utils/customer_scope.py；本模块只接参数、鉴权、调服务、渲染/跳转。

全部入口受 crm_enabled() 开关保护：关闭时 404，避免存量部署出现半成品页面。
"""
from flask import (Blueprint, abort, flash, redirect, render_template,
                   request, url_for)
from flask_login import current_user, login_required

from config import crm_enabled
from decorators import module_permission
from extensions import db
from models import Customer, CustomerClaim, User
from repositories import customer_repo as repo
from services import customer_transfer_service as flow
from services import customer_health_service as health
from utils.audit import write_log
from utils.customer_scope import (can_approve_claim, can_release_or_lock,
                                  can_transfer, crm_mode, in_sales_scope,
                                  public_masked, public_query, role_of,
                                  visible_customer_query)

bp = Blueprint("crm", __name__)


def _guard():
    """CRM 未启用或非销售条线一律 404，不暴露入口。"""
    if not crm_enabled() or not in_sales_scope(current_user):
        abort(404)


def _customer(cid):
    customer = db.session.get(Customer, cid)
    if customer is None:
        abort(404)
    return customer


# -------------------------------------------------------------- 公共客户池

@bp.route("/crm/public")
@login_required
@module_permission("customer", "view")
def public_pool():
    """公共池：未绑定前只显示企业名称+地区（服务端白名单脱敏）。"""
    _guard()
    q = (request.args.get("q") or "").strip()
    region = (request.args.get("region") or "").strip()
    query = public_query(q, region)
    total = query.count()
    per_page = 20
    page = max(1, request.args.get("page", 1, type=int) or 1)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    rows = query.order_by(Customer.created_at.desc()).offset(
        (page - 1) * per_page).limit(per_page).all()
    return render_template(
        "crm_public_pool.html",
        customers=[public_masked(c) for c in rows],
        total=total, page_num=page, pages=pages,
        filters=request.args.to_dict(),
        can_lock=can_release_or_lock(current_user),
    )


@bp.route("/crm/public/<int:cid>/claim", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def claim(cid):
    """员工认领公共客户 → 生成纸条给部门经理审批。"""
    _guard()
    customer = _customer(cid)
    try:
        row = flow.claim(customer, current_user)
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        approver = row.approver_name or "总经理"
        flash(f"认领申请已提交，等待 {approver} 审批", "success")
    return redirect(url_for("crm.public_pool"))


@bp.route("/crm/public/<int:cid>/lock", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def lock_public(cid):
    """总经理锁定公共客户：员工侧立即不可见。"""
    _guard()
    if not can_release_or_lock(current_user):
        abort(403)
    customer = _customer(cid)
    try:
        flow.lock(customer, reason=request.form.get("reason", ""))
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash("已锁定，该客户对员工不可见", "success")
    return redirect(url_for("crm.public_pool"))


# -------------------------------------------------------------- 认领审批

@bp.route("/crm/claims")
@login_required
@module_permission("customer", "view")
def claims():
    """待我审批的认领单：部门经理看本部门，总经理/超管看全部。"""
    _guard()
    role = role_of(current_user)
    query = CustomerClaim.query.filter(CustomerClaim.status == "pending")
    if role == "manager":
        dept_ids = [u.id for u in User.query.filter_by(
            dept_id=current_user.dept_id).all()]
        query = query.filter(CustomerClaim.claimant_id.in_(dept_ids))
    elif role == "staff":
        query = query.filter(CustomerClaim.claimant_id == current_user.id)
    rows = query.order_by(CustomerClaim.submitted_at.desc()).all()
    return render_template("crm_claims.html", claims=rows, role=role)


@bp.route("/crm/claims/<int:cid>/<action>", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def decide_claim(cid, action):
    """审批认领：approve 通过 / reject 驳回释放回公共池。"""
    _guard()
    row = db.session.get(CustomerClaim, cid)
    if row is None:
        abort(404)
    claimant = db.session.get(User, row.claimant_id)
    if not can_approve_claim(current_user, claimant):
        abort(403)
    if action not in ("approve", "reject"):
        abort(400)
    try:
        flow.approve_claim(row, action == "approve", opinion=request.form.get("opinion", ""))
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash("认领已通过" if action == "approve" else "已驳回，客户退回公共池", "success")
    return redirect(url_for("crm.claims"))


# -------------------------------------------------------------- 移交 / 释放

@bp.route("/crm/customers/<int:cid>/transfer", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def transfer(cid):
    """客户移交：经理本部门内、总经理跨部门；接收人下拉按角色收敛。"""
    _guard()
    customer = _customer(cid)
    role = role_of(current_user)
    # 可见性 + 移交权限双重校验
    from utils.customer_scope import in_scope
    if not in_scope(customer, current_user) or not can_transfer(current_user, customer):
        abort(403)
    candidates = repo.active_users()
    if role == "manager":
        candidates = [u for u in candidates if u.dept_id == current_user.dept_id]
    candidates = [u for u in candidates if u.id != customer.owner_id]
    if request.method == "GET":
        return render_template("crm_transfer.html", customer=customer, candidates=candidates)
    to_id = request.form.get("to_user_id", type=int)
    target = db.session.get(User, to_id) if to_id else None
    if target is None or target not in candidates:
        flash("接收人无效或不在授权范围", "error")
        return redirect(url_for("crm.transfer", cid=cid))
    # 二次确认：表单必须带 confirm=1，防止误触/越权直接调用
    if request.form.get("confirm") != "1":
        flash("未确认移交，未做任何变更", "error")
        return redirect(url_for("crm.transfer", cid=cid))
    try:
        flow.transfer(customer, target, reason=request.form.get("reason", ""))
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash(f"客户已移交给 {target.real_name}，原持有人不再可见", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/crm/customers/<int:cid>/release", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def release(cid):
    """总经理把私有客户释放回公共池。"""
    _guard()
    if not can_release_or_lock(current_user):
        abort(403)
    customer = _customer(cid)
    try:
        flow.release(customer, reason=request.form.get("reason", ""))
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash("已释放到公共客户池", "success")
    return redirect(url_for("customers.list_customers"))


# -------------------------------------------------------------- 进展看板

@bp.route("/crm/board")
@login_required
@module_permission("customer", "view")
def board():
    """进展看板：超管/总经理全量、经理本部门、员工仅自己。"""
    _guard()
    rows = health.stale_board(current_user)
    visible = visible_customer_query(current_user).all()
    healthy = [c for c in visible if not health.is_stale(c)]
    return render_template(
        "crm_board.html",
        stale=rows, stale_count=len(rows),
        healthy_count=len(healthy), total=len(visible),
        role=role_of(current_user),
        stale_days=_stale_threshold(),
    )


def _stale_threshold():
    from config import crm_stale_days
    return crm_stale_days()


# -------------------------------------------------------------- 客户关系智能体

@bp.route("/crm/assistant")
@login_required
@module_permission("customer", "view")
def assistant_page():
    """智能体入口：只在该账号可见范围回答问题。"""
    _guard()
    from services import ai_gateway
    return render_template("crm_assistant.html", ready=ai_gateway.available())


@bp.route("/crm/assistant/message", methods=["POST"])
@login_required
@module_permission("customer", "view")
def assistant_message():
    """智能体问答：只读工具，身份只认 session。"""
    _guard()
    from flask import jsonify
    from services import crm_agent_service as agent
    from utils.ai_ocr import AiError

    message = (request.form.get("message") or "").strip()
    if not message:
        return jsonify(ok=False, error="请输入问题。")
    import json
    try:
        history = json.loads(request.form.get("history") or "[]")
    except (ValueError, TypeError):
        history = []
    meta = {}
    try:
        reply = agent.chat(message, history=history, meta=meta)
    except AiError as exc:
        return jsonify(ok=False, error=str(exc))
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=f"智能体调用失败：{exc}")
    write_log("客户关系智能体", "客户", None, message[:120],
              operator=current_user.real_name or current_user.username)
    db.session.commit()
    return jsonify(ok=True, reply=reply)


# -------------------------------------------------------------- 离职交接

@bp.route("/crm/handover/<int:uid>", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def handover(uid):
    """离职一键移交/释放：上级领导冻结账号并批量处理客户。"""
    _guard()
    if role_of(current_user) not in ("manager", "gm", "super"):
        abort(403)
    leaving = db.session.get(User, uid)
    if leaving is None:
        abort(404)
    if role_of(current_user) == "manager" and leaving.dept_id != current_user.dept_id:
        abort(403)
    owned = Customer.query.filter_by(owner_id=uid, pool="private").all()
    if request.method == "GET":
        return render_template(
            "crm_handover.html", leaving=leaving, owned=owned,
            candidates=[u for u in repo.active_users() if u.id != uid],
        )
    mode = request.form.get("mode")
    ids = [int(x) for x in request.form.getlist("customer_ids") if x.isdigit()]
    if mode == "release":
        n = flow.batch_release(leaving, customer_ids=ids or None)
        flash(f"已释放 {n} 家客户到公共池", "success")
    elif mode == "transfer":
        to = db.session.get(User, request.form.get("to_user_id", type=int))
        if to is None:
            flash("接收人无效", "error")
            return redirect(url_for("crm.handover", uid=uid))
        n = flow.batch_transfer(leaving, to, customer_ids=ids or None)
        flash(f"已移交 {n} 家客户给 {to.real_name}", "success")
    else:
        flash("请选择移交或释放", "error")
        return redirect(url_for("crm.handover", uid=uid))
    if request.form.get("freeze") == "1":
        leaving.status = "停用"
        write_log("冻结账号", "员工", leaving.username, "离职交接冻结",
                  operator=current_user.real_name)
        db.session.commit()
        flash("账号已冻结", "success")
    return redirect(url_for("crm.board"))
