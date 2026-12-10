"""CRM 客户资产流转表现层：公共池、认领审批、移交/释放/锁定/解锁、进展看板、离职交接。

业务规则在 services/customer_transfer_service.py、services/customer_health_service.py，
池状态/释放原因字典在 domain/customer_pool.py，可见性在 utils/customer_scope.py；
本模块只接参数、鉴权、调服务、渲染/跳转（AGENTS §2.2）。

入口按销售条线（``in_sales_scope``）收敛：非销售部门一律 404，不暴露入口。
2026-12-10 起 ``crm_enabled`` 开关已移除，CRM 能力始终开启。
"""
from collections import Counter

from flask import (Blueprint, abort, flash, jsonify, redirect, render_template,
                   request, url_for)
from flask_login import current_user, login_required
from sqlalchemy import or_

from decorators import module_permission
from domain import customer as customer_rules
from domain import customer_pool as pool_rules
from domain.context import GM, MANAGER, SUPER
from extensions import db
from models import (SEGMENT_VALUES, Customer, CustomerClaim, CustomerCoOwner,
                    CustomerReleaseRequest, User, normalize_segment)
from repositories import customer_repo as repo
from services import customer_coowner_service as coowners
from services import customer_health_service as health
from services import customer_release_service as release_service
from services import customer_transfer_service as flow
from services import crm_stats_service as crm_stats
from services import customer_map_service as map_svc
from services import recycle_service as recycle
from utils.audit import write_log
from utils.context_factory import build_permission_context
from utils.customer_scope import (can_approve_claim, can_lock_customer,
                                  can_transfer, crm_mode, in_scope,
                                  in_sales_scope, public_masked, public_query,
                                  public_segment_scope_label, role_of)
from utils.data_scope import ScopeViolationError
from utils.release_scope import (
    can_apply_release,
    can_approve_release,
    can_direct_release,
)

bp = Blueprint("crm", __name__)

# 公共池列表每页条数、锁定区最多展示条数（避免无分页的长列表）
PER_PAGE = 20
LOCKED_PREVIEW = 50


def _guard():
    """非销售条线一律 404，不暴露入口。"""
    if not in_sales_scope(current_user):
        abort(404)


def _health_admin_guard():
    """健康度规则仅总经理/超管维护；服务端强制，不以卡片隐藏代替。"""
    _guard()
    ctx = build_permission_context(current_user)
    if ctx.role not in (GM, SUPER):
        abort(403)
    return ctx


def _health_params_from_form(metric):
    """把看板表单中当前指标对应的参数收集成服务层输入。"""
    if metric == "followup_freq":
        return {
            "target": request.form.get("followup_target"),
            "window_days": request.form.get("followup_window_days"),
        }
    if metric == "stale_days":
        return {
            "full_days": request.form.get("stale_full_days"),
            "half_days": request.form.get("stale_half_days"),
            "zero_days": request.form.get("stale_zero_days"),
        }
    if metric == "deal":
        return {"window_days": request.form.get("deal_window_days")}
    return {}


def _agent_guard():
    """§12.5：客户关系智能体按 ``agent.customer_agent`` 授权点控制。

    未授权账号入口 403（V1.3 §12.5：入口不可见、接口 403、不产生模型调用与费用）。
    授权判定统一走 ``crm_agent_service.agent_authorized``（唯一口径）。
    """
    from services import crm_agent_service as agent

    if not agent.agent_authorized(build_permission_context(current_user)):
        abort(403)


def _customer(cid):
    customer = db.session.get(Customer, cid)
    if customer is None or customer.is_deleted:
        abort(404)
    return customer


# 模板只读钩子：把服务层的「谁能管理协办」「上限几人」口径带进模板，避免在 Jinja 里
# 复制一遍规则。模板显隐只影响观感，真正的权限判定在 customer_coowner_service 强制。
@bp.app_template_global("can_manage_coowners")
def _tpl_can_manage_coowners(customer, user=None):
    return coowners.can_manage_coowners(customer, user or current_user)


@bp.app_template_global("coowner_quota")
def _tpl_coowner_quota():
    return coowners.MAX_ACTIVE_COOWNERS


@bp.app_template_global("can_review_recycle")
def _tpl_can_review_recycle():
    """模板显隐：能否进入「回收候选复核」（员工一律不可见）。

    纯观感，真正的权限判定在 ``recycle_service.can_review_list`` /
    ``can_review_customer`` 服务端强制（AGENTS §2.3）。
    """
    return recycle.can_review_list(build_permission_context(current_user))


@bp.app_template_global("can_use_agent")
def _tpl_can_use_agent():
    """模板显隐：能否使用「客户关系智能体」（V1.3 §12.5 授权点）。

    纯观感；真正的 403 判定在 ``_agent_guard()`` / ``crm_agent_service.chat``。
    """
    from services import crm_agent_service as agent

    return agent.agent_authorized(build_permission_context(current_user))


@bp.app_template_global("can_apply_customer_release")
def _tpl_can_apply_customer_release(customer):
    """模板显隐：仅当前主负责人可看到释放申请入口。"""
    return can_apply_release(customer, build_permission_context(current_user))


@bp.app_template_global("can_direct_release_customer")
def _tpl_can_direct_release_customer(customer):
    """模板显隐：本部门经理 / GM / 超管可看到直接释放与审批入口。"""
    return can_direct_release(customer, build_permission_context(current_user))


@bp.app_template_global("release_reason_items")
def _tpl_release_reason_items():
    return pool_rules.reason_display_items()


@bp.app_template_global("release_reason_name")
def _tpl_release_reason_name(code):
    return pool_rules.release_reason_label(code)


# -------------------------------------------------------------- 公共客户池

def _pool_row(customer):
    """公共池行：脱敏白名单 + §5.5 分区标注（无效客户区/归档 + 原因名）。

    只加"分区/原因"这类 V1.3 明确要求的展示口径，不扩白名单字段
    （R2-1：联系人/电话/地址/进展一律不下发）。
    """
    row = public_masked(customer)
    row["zone"] = pool_rules.release_zone(customer.release_reason)
    row["invalid"] = pool_rules.is_invalid_reason(customer.release_reason)
    row["claimable"] = pool_rules.is_claimable_reason(customer.release_reason)
    row["reason_name"] = pool_rules.release_reason_label(customer.release_reason)
    return row


def _zone_query(query, zone):
    """按释放原因归类映射生成视图筛选条件（§5.6：分区不落物理表）。

    默认视图排除「归档」（客户停业或转产，不进公共池列表）；显式选归档才看。
    """
    if zone == pool_rules.ZONE_INVALID:
        return query.filter(Customer.release_reason.in_(pool_rules.INVALID_ZONE_CODES))
    if zone == pool_rules.ZONE_CLAIMABLE:
        return query.filter(or_(
            Customer.release_reason.is_(None),
            Customer.release_reason.in_(pool_rules.CLAIMABLE_ZONE_CODES),
        ))
    if zone == pool_rules.ZONE_ARCHIVED:
        return query.filter(Customer.release_reason.in_(pool_rules.ARCHIVED_ZONE_CODES))
    # 未选分区：排除归档，NULL 原因（历史/未释放的公共客户）归入可认领区
    return query.filter(or_(
        Customer.release_reason.is_(None),
        Customer.release_reason.notin_(pool_rules.ARCHIVED_ZONE_CODES),
    ))


@bp.route("/crm/public")
@login_required
@module_permission("customer", "view")
def public_pool():
    """公共池：认领前只显示企业名称+地区（服务端白名单脱敏）。

    分区按释放原因归类映射（可认领区 / 无效客户区 / 归档），无效客户标注「无效」
    且仍可被认领（§5.5）。总经理可在此看到已锁定客户并发起解锁。
    """
    _guard()
    ctx = build_permission_context(current_user)
    q = (request.args.get("q") or "").strip()
    region = (request.args.get("region") or "").strip()
    zone = (request.args.get("zone") or "").strip()
    query = _zone_query(public_query(q, region, ctx=ctx), zone)
    total = query.count()
    page = max(1, request.args.get("page", 1, type=int) or 1)
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page = min(page, pages)
    rows = query.order_by(Customer.created_at.desc()).offset(
        (page - 1) * PER_PAGE).limit(PER_PAGE).all()
    can_lock = can_lock_customer(current_user)
    locked = []
    if can_lock:
        locked = (
            Customer.query.filter(
                Customer.pool_status == pool_rules.LOCKED,
                Customer.is_deleted.is_(False),
            )
            .order_by(Customer.created_at.desc())
            .limit(LOCKED_PREVIEW)
            .all()
        )
    return render_template(
        "crm_public_pool.html",
        customers=[_pool_row(c) for c in rows],
        total=total, page_num=page, pages=pages,
        filters=request.args.to_dict(),
        can_lock=can_lock,
        # C1 / 施工单 0010（2026-12-08 追加裁定）：公共池按「本板块 ∪ 未分类」分区，
        # 页面提示当前范围；存量「未分类」客户由总经理/超管在本页批量打标收敛。
        segment_scope=public_segment_scope_label(ctx),
        can_segment=ctx.role in (GM, SUPER),
        segment_values=SEGMENT_VALUES,
        locked_customers=[_pool_row(c) for c in locked],
        zones=(pool_rules.ZONE_CLAIMABLE, pool_rules.ZONE_INVALID,
               pool_rules.ZONE_ARCHIVED),
        reason_items=pool_rules.lock_reason_items(),
    )


@bp.route("/crm/public/segment", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def public_pool_segment():
    """公共池批量打标（C1 追加裁定 2026-12-08）：把存量「未分类」客户人工归类。

    为什么需要这个入口：0010 迁移时没有部门打过标签，存量公共池客户（``dept_id``
    已清空）的 ``segment`` 全是「未分类」。公共池闸门已改为「本板块 ∪ 未分类」，
    这些客户对每个已打标签的部门照旧可见；本入口让它们能被**逐批**归入真实板块，
    收敛掉兜底集合（见 `utils/customer_scope.py` 的板块分区说明）。

    规则（口径唯一，路由只做参数校验与转发，不复制业务判定）：
    * **仅总经理 / 超管**：销售员工与部门经理一律 403（服务端强制；前端隐藏按钮
      不构成权限控制，AGENTS §2.3）；
    * **只认非私有客户**（``pool_status`` 为 public / locked）：私有客户的板块随
      归属部门，由 ``models.sync_customer_segment`` 单一口径派生，禁止手工改，
      否则会出现「部门标签说国内、客户字段说国外」的两套口径；
    * **只写 ``segment``**：``pool_status`` / ``owner_id`` / ``dept_id`` 一律不动
      —— 打标 ≠ 认领，不形成归属、不改池状态；
    * 留痕：写一条汇总 ``op_logs``（操作人 / 勾选数量 / 原值分布 → 新值 / 时间由
      ``created_at`` 记录），并**逐条**再写一条，否则无法按客户审计（AGENTS §2.6）。
    """
    _guard()
    ctx = build_permission_context(current_user)
    if ctx.role not in (GM, SUPER):
        abort(403)  # 员工 / 部门经理：403，且此行之前不做任何写库动作

    # 新板块取值必须是字典内的三项（含「未分类」，允许人工撤销打标）
    raw = (request.form.get("segment") or "").strip()
    if raw not in SEGMENT_VALUES:
        flash(f"板块取值「{raw}」不在字典范围，未做任何变更", "error")
        return redirect(url_for("crm.public_pool"))
    new_segment = normalize_segment(raw)

    ids = [int(x) for x in request.form.getlist("customer_ids") if x.isdigit()]
    if not ids:
        flash("请先勾选要打标的公共池客户", "error")
        return redirect(url_for("crm.public_pool"))

    rows = Customer.query.filter(
        Customer.id.in_(ids),
        Customer.is_deleted.is_(False),
        Customer.pool_status != pool_rules.PRIVATE,  # 私有客户板块随归属部门，禁止手工改
    ).all()

    selected = len(ids)
    skipped = selected - len(rows)
    changed = 0
    old_counts = Counter()
    for row in rows:
        old_value = normalize_segment(row.segment)
        if old_value == new_segment:
            continue
        old_counts[old_value] += 1
        row.segment = new_segment  # 只改 segment：不打标池状态/归属
        write_log("公共池打标", "客户", row.customer_no,
                  f"{old_value} → {new_segment}")
        changed += 1

    distribution = "、".join(f"{k} {v} 家" for k, v in sorted(old_counts.items())) or "无"
    write_log(
        "公共池批量打标", "公共池", None,
        f"勾选 {selected} 家，打标 {changed} 家，跳过 {skipped} 家；"
        f"原值分布：{distribution} → {new_segment}",
    )
    db.session.commit()
    message = f"已为 {changed} 家公共池客户打上「{new_segment}」板块"
    if skipped:
        message += f"，跳过 {skipped} 家（不存在 / 已删除 / 私有客户）"
    flash(message, "success")
    return redirect(url_for("crm.public_pool"))


@bp.route("/crm/public/<int:cid>/claim", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def claim(cid):
    """员工认领公共客户 → 生成纸条给部门经理审批。

    C1 / 施工单 0010：**认领也必须过板块闸门**——列表里看不到的跨板块公共客户，
    直接 POST 客户 ID 同样 403。四处（列表/详情/认领/导出）同口径，即 D13 的教训。
    ``customer_visible`` 已把「销售条线 + 板块分区」合并判定，这里只调它一次。
    """
    _guard()
    customer = _customer(cid)
    if not in_scope(customer, current_user):
        abort(403)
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
    """总经理锁定公共客户：员工侧立即不可见（pool_status=locked）。

    原因选填，但给了就必须是锁定原因字典编码（#12：路由只做参数校验）。
    """
    _guard()
    if not can_lock_customer(current_user):
        abort(403)
    reason = (request.form.get("reason") or "").strip()
    if pool_rules.normalize_optional_reason(reason, pool_rules.LOCK_REASONS) is None:
        flash(f"锁定原因「{reason}」不在字典范围", "error")
        return redirect(url_for("crm.public_pool"))
    customer = _customer(cid)
    try:
        flow.lock(customer, actor=current_user, reason=reason)
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash("已锁定，该客户对员工不可见", "success")
    return redirect(url_for("crm.public_pool"))


@bp.route("/crm/public/<int:cid>/unlock", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def unlock_public(cid):
    """解除总经理锁定，客户回公共池可认领区（locked → public）。

    #22：服务层 flow.unlock 早已存在但无路由暴露，这里补上。
    """
    _guard()
    if not can_lock_customer(current_user):
        abort(403)
    reason = (request.form.get("reason") or "").strip()
    if pool_rules.normalize_optional_reason(reason, pool_rules.LOCK_REASONS) is None:
        flash(f"解锁原因「{reason}」不在字典范围", "error")
        return redirect(url_for("crm.public_pool"))
    customer = _customer(cid)
    try:
        flow.unlock(customer, actor=current_user, reason=reason)
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash("已解锁，该客户重新出现在公共池", "success")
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
    """客户移交：经理本部门内、总经理跨部门；接收人下拉按角色收敛。

    R3-6：原因（字典编码）与备注都必填；R3-4：可勾选同时清空协办人；
    R3-7：协办人不能发起移交（也不能作为确认人）。
    """
    _guard()
    customer = _customer(cid)
    role = role_of(current_user)
    # V1.3 §5.1：公共池客户在认领形成归属前不提供完整档案。移交页会渲染
    # 归属/部门/协办等信息，故在读路径上再挡一层（与详情页同一口径）。
    from utils.customer_scope import can_view_full_archive, in_scope
    if not can_view_full_archive(customer, build_permission_context(current_user)):
        abort(403)
    # 可见性 + 移交权限双重校验
    if not in_scope(customer, current_user) or not can_transfer(customer, build_permission_context(current_user)):
        abort(403)
    # R3-7：协办人不能发起移交（前端隐藏按钮不作为权限控制，服务端强制）
    is_coowner = db.session.query(CustomerCoOwner).filter(
        CustomerCoOwner.customer_id == customer.id,
        CustomerCoOwner.user_id == current_user.id,
        CustomerCoOwner.status == "active",
    ).first() is not None
    if is_coowner:
        abort(403)
    candidates = repo.active_users()
    if role == "manager":
        candidates = [u for u in candidates if u.dept_id == current_user.dept_id]
    candidates = [u for u in candidates if u.id != customer.owner_id]
    # R6-6：接收人候选优先展示该客户的协办人，并在确认界面标注该客户协办人数。
    coowner_ids = coowners.coowner_user_ids(customer)
    candidates = coowners.order_handover_candidates(customer, candidates)
    if request.method == "GET":
        return render_template(
            "crm_transfer.html", customer=customer, candidates=candidates,
            reason_items=pool_rules.transfer_reason_items(),
            coowner_ids=coowner_ids, coowner_count=len(coowner_ids),
        )
    to_id = request.form.get("to_user_id", type=int)
    target = db.session.get(User, to_id) if to_id else None
    if target is None or target not in candidates:
        flash("接收人无效或不在授权范围", "error")
        return redirect(url_for("crm.transfer", cid=cid))
    # R3-3 / §2.3：上面那次 can_transfer 发生在解析 target **之前**（GET 也要渲染
    # 表单），所以 can_transfer 的「目标部门」分支当时无目标可判、形同虚设；而
    # 候选人过滤只对部门经理生效，持 customer.transfer 授权的员工可把客户交给
    # 其它部门的人，D66 起还会连归属部门一起搬走。这里在落库前按目标再判一次。
    if not can_transfer(customer, build_permission_context(current_user), target=target):
        abort(403)
    # 二次确认：表单必须带 confirm=1，防止误触/越权直接调用
    if request.form.get("confirm") != "1":
        flash("未确认移交，未做任何变更", "error")
        return redirect(url_for("crm.transfer", cid=cid))
    # R3-6：原因与备注必填，且原因必须是字典编码
    reason = (request.form.get("reason") or "").strip()
    note = (request.form.get("note") or "").strip()
    if pool_rules.normalize_optional_reason(reason, pool_rules.TRANSFER_REASONS) is None:
        flash(f"移交原因「{reason}」不在字典范围", "error")
        return redirect(url_for("crm.transfer", cid=cid))
    if not reason or not note:
        flash("移交必须选择原因并填写备注（V1.3 R3-6）", "error")
        return redirect(url_for("crm.transfer", cid=cid))
    clear_coowners = request.form.get("clear_coowners") == "1"
    try:
        flow.transfer(customer, target, actor=current_user, reason=reason,
                      note=note, clear_coowners=clear_coowners)
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash(f"客户已移交给 {target.real_name}，原持有人不再可见", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/crm/customers/<int:cid>/release", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def release(cid):
    """经理本部门/GM/SUPER 直接释放：原因必须是表 5-4 编码。"""
    _guard()
    customer = _customer(cid)
    if not can_direct_release(customer, build_permission_context(current_user)):
        abort(403)
    reason = (request.form.get("reason") or "").strip()
    if not pool_rules.is_release_reason(reason):
        flash("释放必须选择原因（表 5-4 字典编码），未做任何变更", "error")
        return redirect(url_for("customers.list_customers"))
    try:
        release_service.direct_release(
            customer,
            actor=current_user,
            reason_code=reason,
            note=(request.form.get("note") or "").strip(),
        )
    except release_service.ReleaseError as exc:
        if exc.permission:
            abort(403)
        flash(str(exc), "error")
    else:
        flash("已释放到公共客户池", "success")
    return redirect(url_for("customers.list_customers"))


@bp.route("/crm/customers/<int:cid>/release/apply", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def release_apply(cid):
    """主负责人提交释放申请，客户归属保持不变。"""
    _guard()
    customer = _customer(cid)
    reason = (request.form.get("reason") or "").strip()
    if not pool_rules.is_release_reason(reason):
        flash("释放必须选择原因（表 5-4 字典编码），未做任何变更", "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    try:
        release_service.apply(
            customer,
            current_user,
            reason,
            note=(request.form.get("note") or "").strip(),
        )
    except release_service.ReleaseError as exc:
        if exc.permission:
            abort(403)
        flash(str(exc), "error")
    else:
        flash("释放申请已提交，等待部门经理审批", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/crm/release-requests")
@login_required
@module_permission("customer", "view")
def release_requests():
    """待审批释放申请：默认 HTML，``?format=json`` 保留 JSON 兼容接口。"""
    _guard()
    ctx = build_permission_context(current_user)
    if ctx.role not in (MANAGER, GM, SUPER):
        abort(403)
    query = (
        CustomerReleaseRequest.query
        .join(Customer, CustomerReleaseRequest.customer_id == Customer.id)
        .filter(CustomerReleaseRequest.status == "pending")
    )
    if ctx.role == MANAGER:
        query = query.filter(Customer.dept_id == ctx.dept_id)
    rows = query.order_by(CustomerReleaseRequest.created_at,
                          CustomerReleaseRequest.id).all()
    if (request.args.get("format") or "").strip().lower() == "json":
        return jsonify([
            {
                "id": row.id,
                "customer_id": row.customer_id,
                "customer_no": row.customer.customer_no,
                "customer_name": row.customer.name,
                "applicant_id": row.applicant_id,
                "applicant_name": (
                    row.applicant.real_name if row.applicant else None
                ),
                "reason_code": row.reason_code,
                "note": row.note,
                "status": row.status,
                "created_at": (
                    row.created_at.isoformat() if row.created_at else None
                ),
            }
            for row in rows
        ])
    return render_template(
        "crm_release_requests.html",
        rows=rows,
        can_approve_ids={
            row.id for row in rows
            if can_approve_release(row.customer, ctx)
        },
    )


@bp.route("/crm/release-requests/<int:rid>/decide", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def release_decide(rid):
    """通过或驳回释放申请。"""
    _guard()
    decision = (
        request.form.get("decision")
        or request.form.get("action")
        or ""
    ).strip().lower()
    if decision not in ("approve", "reject"):
        abort(400)
    row = db.session.get(CustomerReleaseRequest, rid)
    if row is None:
        abort(404)
    try:
        release_service.decide(
            row,
            approved=decision == "approve",
            actor=current_user,
            opinion=(request.form.get("opinion") or "").strip(),
        )
    except release_service.ReleaseError as exc:
        if exc.permission:
            abort(403)
        flash(str(exc), "error")
    else:
        flash("释放申请已通过" if decision == "approve" else "释放申请已驳回",
              "success")
    return redirect(url_for("customers.customer_detail", cid=row.customer_id))


# -------------------------------------------------------------- 回收候选复核

# 复核列表页的分页/展示口径
RECYCLE_STATUSES = (
    customer_rules.REVIEW_PENDING,
    customer_rules.REVIEW_EXTENDED,
    customer_rules.REVIEW_REASSIGNED,
    customer_rules.REVIEW_RELEASED,
)


def _recycle_candidates(ctx):
    """改派接收人下拉：总经理可全公司，部门经理限本部门（服务端另有二次校验）。"""
    users = repo.active_users()
    if ctx.role == MANAGER:
        users = [u for u in users if u.dept_id == ctx.dept_id]
    return users


@bp.route("/crm/recycle")
@login_required
@module_permission("customer", "view")
def recycle_list():
    """回收候选复核（V1.3 权限表 line 384：员工禁止 / 部门经理本部门 / 总经理允许）。

    列表只读；释放、延长、改派三个动作都在候选行上闭环（§5.6），
    复核之前客户状态一律不变（§5.4「候选≠释放」）。
    """
    _guard()
    ctx = build_permission_context(current_user)
    if not recycle.can_review_list(ctx):
        abort(403)
    status = (request.args.get("status") or customer_rules.REVIEW_PENDING).strip()
    if status not in RECYCLE_STATUSES:
        status = customer_rules.REVIEW_PENDING
    rows = recycle.list_rows(ctx=ctx, status=status)
    return render_template(
        "crm_recycle.html",
        rows=rows,
        status=status,
        status_items=[(code, customer_rules.REVIEW_RESULT_LABELS[code])
                      for code in RECYCLE_STATUSES],
        release_reasons=pool_rules.reason_display_items(),
        transfer_reasons=pool_rules.transfer_reason_items(),
        extend_max_days=recycle.extend_max_days(),
        stale_days=recycle.stale_days(),
        deadline_hints=[(stage, recycle.deadline_days(stage),
                         customer_rules.STAGE_DEADLINE_ACTIONS[stage])
                        for stage in customer_rules.DEADLINE_STAGES],
        users=_recycle_candidates(ctx),
        role=role_of(current_user),
    )


@bp.route("/crm/recycle/<int:candidate_id>/review", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def recycle_review(candidate_id):
    """二次复核三选一：释放回池 / 延长跟进 / 改派他人（§5.4）。

    权限、必填、状态机与闭环全部在 ``services/recycle_service.review`` 服务端强制；
    本层只接参数、转发 403、flash 结果（AGENTS §2.2）。
    """
    _guard()
    decision = (request.form.get("decision") or "").strip()
    target_id = request.form.get("target_user_id", type=int)
    target = db.session.get(User, target_id) if target_id else None
    try:
        recycle.review(
            candidate_id, decision, actor=current_user,
            reason=request.form.get("reason", ""),
            release_reason=request.form.get("release_reason", ""),
            extend_days=request.form.get("extend_days"),
            target_user=target,
            transfer_reason=request.form.get("transfer_reason", ""),
        )
    except recycle.RecyclePermissionError:
        abort(403)
    except recycle.RecycleError as exc:
        flash(str(exc), "error")
    else:
        flash(f"复核已闭环：{customer_rules.REVIEW_RESULT_LABELS.get(decision, decision)}",
              "success")
    return redirect(url_for("crm.recycle_list", status=""))


# -------------------------------------------------------------- 协办人（表 3-2）

@bp.route("/crm/customers/<int:cid>/coowners/add", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def coowner_add(cid):
    """添加协办人：参数校验 → 服务层（权限/上限/日志/通知都在这层强制）。

    员工调用 → 服务层抛 :class:`CoownerPermissionError` → 403（不靠前端隐藏按钮）。
    """
    _guard()
    customer = _customer(cid)
    user_id = request.form.get("user_id", type=int)
    user = db.session.get(User, user_id) if user_id else None
    if user is None:
        flash("请选择要添加的协办人", "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    try:
        row = coowners.add_coowner(customer, user, actor=current_user)
    except coowners.CoownerPermissionError:
        abort(403)
    except coowners.CoownerError as exc:
        flash(str(exc), "error")
    else:
        flash(f"已添加协办人 {row.user.real_name if row.user else user.real_name}", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/crm/customers/<int:cid>/coowners/<int:coowner_id>/remove",
          methods=["POST"])
@login_required
@module_permission("customer", "edit")
def coowner_remove(cid, coowner_id):
    """解除协办人：软失效 + 通知 + 操作日志；协办人自己调（解除自己）→ 403。"""
    _guard()
    customer = _customer(cid)
    row = db.session.get(CustomerCoOwner, coowner_id)
    if row is None or row.customer_id != customer.id:
        abort(404)
    try:
        coowners.remove_coowner(customer, row.user, actor=current_user)
    except coowners.CoownerPermissionError:
        abort(403)
    except coowners.CoownerError as exc:
        flash(str(exc), "error")
    else:
        flash(f"已解除协办人 {row.user.real_name if row.user else ''}", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


# -------------------------------------------------------------- 进展看板

@bp.route("/crm/board")
@login_required
@module_permission("customer", "view")
def board():
    """维护看板（V1.3 §8.3 表 8-2 / D55）：数据范围与口径全在服务层。

    路由只做权限转发、参数校验与响应组装：8 类指标的取数与聚合统一走
    ``services.crm_stats_service.board_stats``（内部经统一数据范围函数
    ``customer_query`` 取可见客户，AGENTS §2.4 / R5-6）。模板不写业务口径。

    「认领后成交窗口」是看板筛选（query 参数 ``claim_window``：空 = 不限 /
    30 / 60 / 90 / 180 天）；合法性由 ``crm_stats_service.parse_claim_window``
    单点判定，非法值按「不限」处理，不再从系统设置读取。
    """
    _guard()
    claim_window = crm_stats.parse_claim_window(request.args.get("claim_window"))
    data = crm_stats.board_stats(current_user, deal_window_days=claim_window)
    ctx = build_permission_context(current_user)
    if ctx.role in (GM, SUPER):
        data.update(
            health_config=health.health_config(),
            health_dimensions=health.list_dimensions(),
            health_metrics=health.metric_options(),
        )
    return render_template(
        "crm_board.html",
        **data,
    )


@bp.route("/crm/health/dimensions/add", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def health_dimension_add():
    """看板新增健康度维度。"""
    _health_admin_guard()
    metric = (request.form.get("metric") or "").strip()
    try:
        health.add_dimension(
            request.form.get("label"),
            metric,
            request.form.get("weight"),
            _health_params_from_form(metric),
            updated_by=current_user.id,
        )
        db.session.commit()
    except (TypeError, ValueError) as exc:
        db.session.rollback()
        flash(f"健康度维度未新增：{exc}", "error")
    else:
        flash("健康度维度已新增，评分即时生效。", "success")
    return redirect(url_for("crm.board"))


@bp.route("/crm/health/dimensions/save", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def health_dimension_save():
    """保存单条健康度维度的名称、指标、权重、参数、启停和排序。"""
    _health_admin_guard()
    metric = (request.form.get("metric") or "").strip()
    try:
        health.update_dimension(
            request.form.get("dimension_id"),
            label=request.form.get("label"),
            metric=metric,
            weight=request.form.get("weight"),
            params=_health_params_from_form(metric),
            enabled=request.form.get("enabled") == "1",
            sort=request.form.get("sort", type=int) or 0,
            updated_by=current_user.id,
        )
        db.session.commit()
    except (TypeError, ValueError) as exc:
        db.session.rollback()
        flash(f"健康度维度未保存：{exc}", "error")
    else:
        flash("健康度维度已保存，评分即时生效。", "success")
    return redirect(url_for("crm.board"))


@bp.route("/crm/health/dimensions/delete", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def health_dimension_delete():
    """删除健康度维度；服务层保证至少保留一个启用维度。"""
    _health_admin_guard()
    try:
        health.delete_dimension(
            request.form.get("dimension_id"), updated_by=current_user.id
        )
        db.session.commit()
    except (TypeError, ValueError) as exc:
        db.session.rollback()
        flash(f"健康度维度未删除：{exc}", "error")
    else:
        flash("健康度维度已删除，评分即时生效。", "success")
    return redirect(url_for("crm.board"))


# -------------------------------------------------------------- 客户分布地图

def _map_params():
    """解析客户分布地图的筛选与下钻参数（规则与作用域全部在服务端强制）。"""
    return {
        "stage": (request.args.get("stage") or "").strip(),
        "customer_type": (request.args.get("type") or "").strip(),
        "segment": (request.args.get("segment") or "").strip(),
        "biz_segment": (request.args.get("biz_segment") or "").strip(),
        "province": (request.args.get("province") or "").strip(),
        "city": (request.args.get("city") or "").strip(),
        "dept_id": request.args.get("dept_id", type=int),
        "owner_id": request.args.get("owner_id", type=int),
    }


@bp.route("/crm/map")
@login_required
@module_permission("customer", "view")
def map_page():
    """客户分布地图（ECharts）：按登录人数据范围聚合并支持省市/部门/主负责人下钻。"""
    _guard()
    data = map_svc.build_map_data(current_user, **_map_params())
    return render_template("crm_map.html", initial_data=data)


@bp.route("/crm/map/data")
@login_required
@module_permission("customer", "view")
def map_data():
    """客户分布地图 JSON 接口：供筛选切换与下钻异步拉取。"""
    _guard()
    return jsonify(map_svc.build_map_data(current_user, **_map_params()))


# -------------------------------------------------------------- 客户关系智能体

@bp.route("/crm/assistant")
@login_required
@module_permission("customer", "view")
def assistant_page():
    """智能体入口：只在该账号可见范围回答问题。"""
    _guard()
    _agent_guard()
    from services import ai_gateway
    # 示例问题里的天数取系统配置（R5-3 默认 30），不在模板里写死数字（D58）
    return render_template("crm_assistant.html", ready=ai_gateway.available(),
                           stale_days=recycle.stale_days())


@bp.route("/crm/assistant/message", methods=["POST"])
@login_required
@module_permission("customer", "view")
def assistant_message():
    """智能体问答：只走白名单工具，身份只认 session。"""
    _guard()
    _agent_guard()  # §12.5：未授权直接 403，不产生模型调用与费用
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
    owned = Customer.query.filter_by(
        owner_id=uid, pool_status=pool_rules.PRIVATE,
    ).filter(Customer.is_deleted.is_(False)).all()
    if request.method == "GET":
        return render_template(
            "crm_handover.html", leaving=leaving, owned=owned,
            candidates=[u for u in repo.active_users() if u.id != uid],
            reason_items=pool_rules.reason_display_items(),
        )
    mode = request.form.get("mode")
    ids = [int(x) for x in request.form.getlist("customer_ids") if x.isdigit()]
    if mode == "release":
        # R2-8：批量释放同样强制释放原因字典编码（#10 去掉硬编码默认值）
        reason = (request.form.get("reason") or "").strip()
        if not pool_rules.is_release_reason(reason):
            flash("批量释放必须选择释放原因（表 5-4 字典编码），未做任何变更", "error")
            return redirect(url_for("crm.handover", uid=uid))
        try:
            outcome = flow.batch_release_detailed(
                leaving, actor=current_user, reason=reason,
                note=(request.form.get("note") or "").strip(),
                customer_ids=ids or None)
        except ScopeViolationError as exc:
            flash(f"批量释放已整体拒绝，未写入任何数据：{exc}", "error")
            return redirect(url_for("crm.handover", uid=uid))
        flash(f"已释放 {outcome.ok_count} 家客户到公共池", "success")
        for item in outcome.failures:
            flash(f"{item.customer_name or item.customer_id}：{item.reason}", "error")
    elif mode == "transfer":
        to = db.session.get(User, request.form.get("to_user_id", type=int))
        if to is None:
            flash("接收人无效", "error")
            return redirect(url_for("crm.handover", uid=uid))
        try:
            outcome = flow.batch_transfer_detailed(
                leaving, to, actor=current_user, customer_ids=ids or None)
        except ScopeViolationError as exc:
            flash(f"批量移交已整体拒绝，未写入任何数据：{exc}", "error")
            return redirect(url_for("crm.handover", uid=uid))
        flash(f"已移交 {outcome.ok_count} 家客户给 {to.real_name}", "success")
        for item in outcome.failures:
            flash(f"{item.customer_name or item.customer_id}：{item.reason}", "error")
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
