"""CRM 客户资产流转表现层：公共池、认领审批、移交/释放/锁定/解锁、客户看板、离职交接。

业务规则在 services/customer_transfer_service.py、services/customer_health_service.py，
池状态/释放原因字典在 domain/customer_pool.py，可见性在 utils/customer_scope.py；
本模块只接参数、鉴权、调服务、渲染/跳转（AGENTS §2.2）。

入口按销售条线（``in_sales_scope``）收敛：非销售部门一律 404，不暴露入口。
2026-12-10 起 ``crm_enabled`` 开关已移除，CRM 能力始终开启。
"""
from collections import Counter
from datetime import datetime

from flask import (Blueprint, Response, abort, flash, jsonify, redirect,
                   render_template, request, session, url_for)
from flask_login import current_user, login_required
from sqlalchemy import false, or_

from decorators import module_permission
from domain import customer as customer_rules
from domain import customer_pool as pool_rules
from domain.context import GM, MANAGER, SUPER
from extensions import db
from models import (SEGMENT_VALUES, Customer, CustomerClaim, CustomerCoOwner,
                    CustomerReleaseRequest, CustomerTransferRequest, User,
                    normalize_segment)
from repositories import customer_repo as repo
from services import customer_coowner_service as coowners
from services import customer_health_service as health
from services import customer_release_service as release_service
from services import customer_transfer_service as flow
from services import customer_transfer_request_service as transfer_requests
from services import crm_stats_service as crm_stats
from services import customer_map_service as map_svc
from services import notification_service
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
    """健康度规则仅总经理/超管维护（P2-07 入口在客户维护设置）；服务端强制，不以卡片隐藏代替。"""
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


@bp.app_template_global("coowner_candidate_users")
def _tpl_coowner_candidate_users(customer, user=None):
    """模板只读钩子：协办候选员工按操作人数据范围收窄（部门经理仅本部门）。"""
    return coowners.assignable_coowner_users(customer, user or current_user)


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
    row["stage"] = customer.stage
    row["reason_name"] = pool_rules.release_reason_label(customer.release_reason)
    row["released_at"] = customer.released_at
    # 右侧预览只从当前行显式取公开字段，不序列化 ORM 对象。联系人、税号、地址、
    # 备注等敏感字段不进入预览字典，从结构上避免 F12/JSON 绕过脱敏白名单。
    row["industry"] = getattr(customer, "industry", None)
    row["source"] = "公共客户池"
    row["public_note"] = (
        "该客户由原负责人释放进入公共池；当前仅开放下列公开信息。"
    )
    return row


def _annotate_pool_claims(rows):
    """给公共池行补当前 pending 认领，供“撤回申请”与互斥提示使用。"""
    customer_ids = [row["id"] for row in rows if row.get("id") is not None]
    if not customer_ids:
        return rows
    pending = (
        CustomerClaim.query
        .filter(
            CustomerClaim.customer_id.in_(customer_ids),
            CustomerClaim.status == "pending",
        )
        .all()
    )
    by_customer = {row.customer_id: row for row in pending}
    for row in rows:
        claim_row = by_customer.get(row["id"])
        row["pending_claim_id"] = (
            claim_row.id if claim_row is not None else None
        )
        row["pending_own"] = bool(
            claim_row is not None
            and claim_row.claimant_id == getattr(current_user, "id", None)
        )
        row["pending_other"] = bool(
            claim_row is not None
            and claim_row.claimant_id != getattr(current_user, "id", None)
        )
    return rows


def _pool_preview(row):
    """公共池抽屉载荷：字段白名单在这里集中固定。"""
    # V1.3 §5.1：认领前只开放企业名称与所在地区；行业/来源/释放原因/内部说明
    # 一律不进预览载荷，避免通过 JSON 泄露。
    return {
        "id": row["id"],
        "name": row["name"],
        "region": row["region"] or "—",
    }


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
    raw_stage = (request.args.get("stage") or "").strip()
    raw_reason = (request.args.get("reason") or "").strip()
    # 0032 产品大类（2026-12-16）：客户池快筛选项，只筛分不统计。
    product_category = (request.args.get("product_category") or "").strip()
    stage_filter = raw_stage if raw_stage in customer_rules.CUSTOMER_STAGES else ""
    reason_filter = (
        raw_reason if raw_reason in pool_rules.RELEASE_REASON_CODES else ""
    )
    can_lock = can_lock_customer(current_user)
    can_recycle = recycle.can_review_list(ctx)
    tab = (request.args.get("tab") or "claimable").strip()
    if tab not in ("claimable", "locked", "recycle"):
        tab = "claimable"
    if tab == "locked" and not can_lock:
        abort(403)
    if tab == "recycle" and not can_recycle:
        abort(403)

    # 产品大类下拉：只列公共池实际出现的取值（认领前脱敏口径不受影响，
    # 取值本身只是分类标签，不含客户名称）。
    pool_base = public_query("", "", ctx=ctx)
    product_categories = [
        row[0] for row in pool_base.with_entities(Customer.product_category)
        .filter(Customer.product_category.isnot(None),
                Customer.product_category != "").distinct().order_by(
            Customer.product_category).all()
    ]
    query = public_query(q, region, ctx=ctx)
    if product_category:
        query = query.filter(Customer.product_category == product_category)
    if reason_filter:
        # 显式原因筛选优先于“默认排除归档”：选择 CLOSED 时必须有结果。
        query = query.filter(Customer.release_reason == reason_filter)
        if zone:
            query = _zone_query(query, zone)
    else:
        query = _zone_query(query, zone)
    if stage_filter:
        query = query.filter(Customer.stage == stage_filter)
    claimable_total = query.count()

    locked_query = Customer.query.filter(
        Customer.pool_status == pool_rules.LOCKED,
        Customer.is_deleted.is_(False),
    )
    if q:
        locked_query = locked_query.filter(Customer.name.ilike(f"%{q}%"))
    if region:
        locked_query = locked_query.filter(Customer.region == region)
    if product_category:
        locked_query = locked_query.filter(
            Customer.product_category == product_category)
    locked_total = locked_query.count() if can_lock else 0

    recycle_query = recycle.reviewable_query(
        ctx=ctx, status=customer_rules.REVIEW_PENDING
    )
    if q:
        recycle_query = recycle_query.filter(Customer.name.ilike(f"%{q}%"))
    if region:
        recycle_query = recycle_query.filter(Customer.region == region)
    recycle_total = recycle_query.count() if can_recycle else 0

    page = max(1, request.args.get("page", 1, type=int) or 1)
    pages = max(1, (claimable_total + PER_PAGE - 1) // PER_PAGE)
    page = min(page, pages)
    rows = []
    if tab == "claimable":
        rows = query.order_by(Customer.created_at.desc()).offset(
            (page - 1) * PER_PAGE).limit(PER_PAGE).all()
    customers = _annotate_pool_claims([_pool_row(c) for c in rows])

    locked = []
    if can_lock:
        locked = (
            locked_query
            .order_by(Customer.created_at.desc())
            .limit(LOCKED_PREVIEW)
            .all()
        )
    locked_customers = _annotate_pool_claims(
        [_pool_row(c) for c in locked]
    )

    recycle_rows = []
    if can_recycle:
        recycle_rows = recycle.list_rows(
            ctx=ctx, status=customer_rules.REVIEW_PENDING
        )
        recycle_rows = [
            item for item in recycle_rows
            if (
                item["customer"] is not None
                and (not q or q.lower() in (
                    item["customer"].name or "").lower())
                and (not region or item["customer"].region == region)
            )
        ]

    filter_args = {
        key: request.args.get(key)
        for key in ("q", "region", "zone", "stage", "reason", "product_category")
        if request.args.get(key)
    }
    if not stage_filter:
        filter_args.pop("stage", None)
    if not reason_filter:
        filter_args.pop("reason", None)
    preview_rows = customers if tab == "claimable" else locked_customers
    return render_template(
        "crm_public_pool.html",
        customers=customers,
        total=claimable_total, page_num=page, pages=pages,
        filters=filter_args,
        tab=tab,
        tab_counts={
            "claimable": claimable_total,
            "locked": locked_total,
            "recycle": recycle_total,
        },
        can_lock=can_lock,
        can_recycle=can_recycle,
        # C1 / 施工单 0010（2026-12-08 追加裁定）：公共池按「本板块 ∪ 未分类」分区，
        # 页面提示当前范围；存量「未分类」客户由总经理/超管在本页批量打标收敛。
        segment_scope=public_segment_scope_label(ctx),
        can_segment=ctx.role in (GM, SUPER),
        segment_values=SEGMENT_VALUES,
        locked_customers=locked_customers,
        recycle_rows=recycle_rows,
        pool_previews=[_pool_preview(row) for row in preview_rows],
        zones=(pool_rules.ZONE_CLAIMABLE, pool_rules.ZONE_INVALID,
               pool_rules.ZONE_ARCHIVED),
        reason_items=pool_rules.lock_reason_items(),
        release_reason_items=pool_rules.reason_display_items(),
        stages=customer_rules.CUSTOMER_STAGES,
        product_categories=product_categories,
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
    reason = (request.form.get("reason") or "").strip()
    followup_plan = (request.form.get("followup_plan") or "").strip()
    try:
        row = flow.claim(
            customer,
            current_user,
            reason=reason,
            followup_plan=followup_plan,
        )
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        approver = row.approver_name or "总经理"
        flash(f"认领申请已提交，等待 {approver} 审批", "success")
    return redirect(url_for("crm.public_pool"))


@bp.route("/crm/public/claims/<int:claim_id>/withdraw", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def withdraw_claim(claim_id):
    """申请人撤回自己的待审批认领（服务层 ``flow.withdraw_claim``）。

    ``pending → cancelled``，清除客户 pending 镜像并写操作日志。只有申请人本人
    可以撤回，他人（含经理/GM）不能代撤回；越权 POST 一律 403。
    """
    _guard()
    row = db.session.get(CustomerClaim, claim_id)
    if row is None:
        abort(404)
    if row.claimant_id != getattr(current_user, "id", None):
        abort(403)
    try:
        flow.withdraw_claim(row, actor=current_user)
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash("认领申请已撤回，客户已恢复为可认领状态", "success")
    return redirect(url_for("crm.public_pool", tab="claimable"))


@bp.route("/crm/public/<int:cid>/lock", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def lock_public(cid):
    """总经理锁定公共客户：员工侧立即不可见（pool_status=locked）。"""
    _guard()
    if not can_lock_customer(current_user):
        abort(403)
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("锁定原因必填，请选择原因后再锁定", "error")
        return redirect(url_for("crm.public_pool", tab="claimable"))
    if pool_rules.normalize_optional_reason(reason, pool_rules.LOCK_REASONS) is None:
        flash(f"锁定原因「{reason}」不在字典范围", "error")
        return redirect(url_for("crm.public_pool", tab="claimable"))
    customer = _customer(cid)
    try:
        flow.lock(customer, actor=current_user, reason=reason)
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash("已锁定，该客户对员工不可见", "success")
    return redirect(url_for("crm.public_pool", tab="locked"))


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

# 历史记录包含正常审批结论，以及撤回/超时失效的可追溯记录。
CLAIM_HISTORY_STATUSES = ("approved", "rejected", "cancelled", "expired")


def _claim_scope_query(ctx):
    """认领单数据范围：员工本人、经理本部门申请人、GM/超管全部。"""
    query = CustomerClaim.query
    if ctx.role == MANAGER:
        dept_users = db.session.query(User.id).filter(User.dept_id == ctx.dept_id)
        return query.filter(CustomerClaim.claimant_id.in_(dept_users))
    if ctx.role == "staff":
        return query.filter(CustomerClaim.claimant_id == ctx.user_id)
    if ctx.role in (GM, SUPER):
        return query
    return query.filter(false())


def _claim_snapshot(row, ctx):
    """认领详情快照与三类风险提示；只读，不改变审批状态。"""
    customer = row.customer
    claimant = row.claimant
    duplicate_count = 0
    if customer is not None:
        duplicate_filters = []
        if customer.std_name:
            duplicate_filters.append(Customer.std_name == customer.std_name)
        if customer.tax_no:
            duplicate_filters.append(Customer.tax_no == customer.tax_no)
        if duplicate_filters:
            duplicate_count = (
                Customer.query
                .filter(
                    Customer.id != customer.id,
                    Customer.is_deleted.is_(False),
                    or_(*duplicate_filters),
                )
                .count()
            )

    customer_dept = getattr(customer, "dept_id", None)
    claimant_dept = getattr(claimant, "dept_id", None)
    cross_dept = bool(
        customer_dept is not None
        and claimant_dept is not None
        and customer_dept != claimant_dept
    )
    locked = bool(
        customer is not None
        and customer.pool_status == pool_rules.LOCKED
    )
    risk_items = [
        {
            "label": "重复客户",
            "hit": duplicate_count > 0,
            "detail": (
                f"发现 {duplicate_count} 条同名称/税号记录"
                if duplicate_count else "未发现重复档案"
            ),
        },
        {
            "label": "跨部门",
            "hit": cross_dept,
            "detail": (
                "申请人部门与客户原归属部门不同"
                if cross_dept else "未发现跨部门归属冲突"
            ),
        },
        {
            "label": "锁定",
            "hit": locked,
            "detail": (
                "客户当前已被锁定，审批通过会被服务端拒绝"
                if locked else "客户未锁定"
            ),
        },
    ]
    return {
        "row": row,
        "customer": customer,
        "claimant": claimant,
        "claimant_dept": getattr(getattr(claimant, "dept", None), "name", None),
        "reason_name": (
            pool_rules.release_reason_label(customer.release_reason)
            if customer is not None else None
        ),
        "claim_reason": row.reason,
        "followup_plan": row.followup_plan,
        "can_decide": bool(
            row.status == "pending" and can_approve_claim(ctx, claimant)
        ),
        "sla": flow.claim_sla_state(row),
        "risk_items": risk_items,
    }


def _emit_first_followup(row):
    """审批通过前登记首次跟进待办；随 ``flow.approve_claim`` 的业务事务提交。"""
    customer = row.customer
    claimant = row.claimant
    if customer is None or claimant is None:
        return []
    return notification_service.emit(
        "claim.approved.first_followup",
        "customer",
        customer.customer_no,
        claimant,
        "认领已通过：请完成首次跟进",
        "客户已归属到你名下，请尽快记录首次跟进并设置下次跟进时间。",
        f"/customers/{customer.id}",
        channels=("inapp",),
    )


@bp.route("/crm/claims")
@login_required
@module_permission("customer", "view")
def claims():
    """认领工作台：待审批 + 已处理历史，均按同一数据范围收敛。"""
    _guard()
    ctx = build_permission_context(current_user)
    base = _claim_scope_query(ctx)
    pending_rows = (
        base.filter(CustomerClaim.status == "pending")
        .order_by(CustomerClaim.submitted_at.desc(), CustomerClaim.id.desc())
        .limit(200)
        .all()
    )
    history_rows = (
        base.filter(CustomerClaim.status.in_(CLAIM_HISTORY_STATUSES))
        .order_by(
            CustomerClaim.approved_at.desc(),
            CustomerClaim.submitted_at.desc(),
            CustomerClaim.id.desc(),
        )
        .limit(200)
        .all()
    )
    tab = (request.args.get("tab") or "pending").strip()
    if tab not in ("pending", "history"):
        tab = "pending"
    active_rows = pending_rows if tab == "pending" else history_rows
    selected_id = request.args.get("claim_id", type=int)
    selected_row = next(
        (row for row in active_rows if row.id == selected_id),
        active_rows[0] if active_rows else None,
    )
    batch_results = session.pop("claim_batch_results", None)
    now = datetime.now()
    sla_states = {
        row.id: flow.claim_sla_state(row, now=now) for row in pending_rows
    }
    # 申请人撤回释放申请的入口：释放审批页仅经理/GM 可进，员工看不到自己的申请，
    # 因此在认领工作台集中展示「我的待审批释放申请」并给出撤回按钮。
    my_release_rows = (
        CustomerReleaseRequest.query
        .filter(
            CustomerReleaseRequest.applicant_id == ctx.user_id,
            CustomerReleaseRequest.status == "pending",
        )
        .order_by(CustomerReleaseRequest.created_at.desc(),
                  CustomerReleaseRequest.id.desc())
        .all()
    )
    return render_template(
        "crm_claims.html",
        role=ctx.role,
        tab=tab,
        pending_rows=pending_rows,
        history_rows=history_rows,
        decidable_ids={
            row.id for row in pending_rows
            if can_approve_claim(ctx, row.claimant)
        },
        sla_states=sla_states,
        my_release_rows=my_release_rows,
        selected_id=selected_row.id if selected_row is not None else None,
        snapshot=_claim_snapshot(selected_row, ctx) if selected_row else None,
        batch_results=batch_results,
    )


@bp.route("/crm/claims/batch", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def batch_decide_claims():
    """批量同意/驳回：先整体鉴权，再逐条执行并返回成功/失败清单。"""
    _guard()
    ctx = build_permission_context(current_user)
    action = (request.form.get("action") or "").strip()
    opinion = (request.form.get("opinion") or "").strip()
    if action not in ("approve", "reject"):
        abort(400)
    raw_ids = request.form.getlist("claim_ids")
    claim_ids = []
    for raw in raw_ids:
        try:
            claim_id = int(raw)
        except (TypeError, ValueError):
            continue
        if claim_id not in claim_ids:
            claim_ids.append(claim_id)
    if not claim_ids:
        flash("请先勾选至少一条认领申请", "error")
        return redirect(url_for("crm.claims", tab="pending"))

    rows = CustomerClaim.query.filter(CustomerClaim.id.in_(claim_ids)).all()
    by_id = {row.id: row for row in rows}
    # 批量写操作先做整体鉴权：只要包含一条越权单，整个请求 403，且不执行任何一条。
    for claim_id in claim_ids:
        row = by_id.get(claim_id)
        if row is not None and not can_approve_claim(ctx, row.claimant):
            abort(403)
    if action == "reject" and not opinion:
        flash("批量驳回必须填写驳回原因", "error")
        return redirect(url_for("crm.claims", tab="pending"))

    results = []
    for claim_id in claim_ids:
        row = by_id.get(claim_id)
        if row is None:
            results.append({
                "ok": False,
                "claim_id": claim_id,
                "customer": f"认领单 #{claim_id}",
                "message": "记录不存在",
            })
            continue
        customer_name = row.customer.name if row.customer is not None else "—"
        try:
            if action == "approve":
                _emit_first_followup(row)
            flow.approve_claim(
                row,
                action == "approve",
                actor=current_user,
                opinion=opinion,
            )
        except flow.TransferError as exc:
            results.append({
                "ok": False,
                "claim_id": claim_id,
                "customer": customer_name,
                "message": str(exc),
            })
        else:
            results.append({
                "ok": True,
                "claim_id": claim_id,
                "customer": customer_name,
                "message": "已同意" if action == "approve" else "已驳回",
            })

    session["claim_batch_results"] = results
    ok_count = sum(1 for item in results if item["ok"])
    fail_count = len(results) - ok_count
    flash(
        f"批量审批完成：成功 {ok_count} 条，失败 {fail_count} 条",
        "success" if fail_count == 0 else "error",
    )
    return redirect(url_for("crm.claims", tab="pending"))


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
    opinion = (request.form.get("opinion") or "").strip()
    if action == "reject" and not opinion:
        flash("驳回必须填写原因", "error")
        return redirect(url_for("crm.claims", tab="pending", claim_id=row.id))
    try:
        if action == "approve":
            _emit_first_followup(row)
        flow.approve_claim(row, action == "approve", opinion=opinion)
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash("认领已通过" if action == "approve" else "已驳回，客户退回公共池", "success")
    return redirect(url_for("crm.claims", tab="pending"))


@bp.route("/crm/claims/return-overdue/<int:cid>", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def return_overdue_claim(cid):
    """经理退回超过 SLA 的待审批认领：pending→cancelled，原因必填。

    权限与「审批认领」同一口径（本部门申请人 / GM / 超管）；是否确实超时、
    原因必填与客户 ``claim_status`` 清理都由服务层强制。
    """
    _guard()
    row = db.session.get(CustomerClaim, cid)
    if row is None:
        abort(404)
    claimant = db.session.get(User, row.claimant_id)
    if not can_approve_claim(current_user, claimant):
        abort(403)
    reason = (request.form.get("reason") or "").strip()
    try:
        flow.return_overdue_claim(row, actor=current_user, reason=reason)
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash("超时认领申请已退回，客户恢复为可认领状态", "success")
    return redirect(url_for("crm.claims", tab="pending"))


# -------------------------------------------------------------- 移交 / 释放

BATCH_TRANSFER_TEMPLATE = "crm_transfer_batch.html"


def _batch_ids_from_values(values):
    """解析 ``ids=1,2,3`` 与重复 ``id=1&id=2``，保持勾选顺序并去重。"""
    ids = []
    seen = set()
    entries = list(values.getlist("ids")) + list(values.getlist("id"))
    for entry in entries:
        normalized = (entry or "").replace("，", ",")
        for token in normalized.split(","):
            token = token.strip()
            if not token.isdigit():
                continue
            cid = int(token)
            if cid in seen:
                continue
            seen.add(cid)
            ids.append(cid)
    return ids


def _batch_pool_label(status):
    return pool_rules.POOL_STATUS_LABELS.get(status, status or "—")


def _batch_preview_rows(ctx, customer_ids, target=None):
    """批量移交预览：只读整理每条的归属与冲突，不在蓝图内写库。"""
    if not customer_ids:
        return []

    customers = Customer.query.filter(Customer.id.in_(customer_ids)).all()
    by_id = {customer.id: customer for customer in customers}
    coowner_rows = (
        CustomerCoOwner.query
        .filter(
            CustomerCoOwner.customer_id.in_(customer_ids),
            CustomerCoOwner.status == "active",
        )
        .all()
    )
    coowners_by_customer = {}
    for row in coowner_rows:
        coowners_by_customer.setdefault(row.customer_id, set()).add(row.user_id)

    pending_claim_ids = {
        row.customer_id
        for row in CustomerClaim.query.filter(
            CustomerClaim.customer_id.in_(customer_ids),
            CustomerClaim.status == "pending",
        ).all()
    }
    pending_release_ids = {
        row.customer_id
        for row in CustomerReleaseRequest.query.filter(
            CustomerReleaseRequest.customer_id.in_(customer_ids),
            CustomerReleaseRequest.status == "pending",
        ).all()
    }

    rows = []
    for cid in customer_ids:
        customer = by_id.get(cid)
        if customer is None or customer.is_deleted:
            rows.append({
                "id": cid,
                "customer_no": None,
                "name": f"客户 #{cid}（不可访问）",
                "owner_id": None,
                "owner_name": "—",
                "dept_name": "—",
                "stage": "—",
                "pool_status": None,
                "pool_label": "—",
                "coowner_count": 0,
                "coowner_ids": set(),
                "can_execute": False,
                "conflict_kind": "unauthorized",
                "reason": "越权：客户不存在或不在当前数据范围",
            })
            continue

        visible = in_scope(customer, current_user)
        coowner_ids = coowners_by_customer.get(customer.id, set())
        actor_is_coowner = (
            ctx.user_id is not None and ctx.user_id in coowner_ids
        )
        is_pending_claim = (
            customer.claim_status == pool_rules.CLAIM_STATUS_PENDING
            or customer.id in pending_claim_ids
            or customer.id in pending_release_ids
        )
        reason = None
        conflict_kind = None

        if not visible:
            reason = "越权：客户不在当前数据范围"
            conflict_kind = "unauthorized"
        elif customer.pool_status == pool_rules.LOCKED:
            reason = "锁定：已锁定客户不能批量移交"
            conflict_kind = "locked"
        elif is_pending_claim:
            reason = "审批中：该客户存在待处理认领或释放申请"
            conflict_kind = "approval_pending"
        elif customer.pool_status != pool_rules.PRIVATE:
            reason = "非私有：只有私有客户可以移交"
            conflict_kind = "not_private"
        elif ctx.role == MANAGER and customer.dept_id != ctx.dept_id:
            reason = "越权 / 跨部门：客户不属于当前经理部门"
            conflict_kind = "cross_dept"
        elif actor_is_coowner:
            reason = "协办：当前账号是该客户协办人，不能发起移交"
            conflict_kind = "coowner"
        elif not can_transfer(customer, ctx):
            reason = "越权：当前角色不能移交该客户"
            conflict_kind = "unauthorized"
        elif target is not None:
            if target.id == customer.owner_id:
                reason = "原负责人相同：接收人已是该客户主负责人"
                conflict_kind = "same_owner"
            elif not getattr(target, "can_login", True):
                reason = "接收人不是启用账号，不能接收客户"
                conflict_kind = "receiver_disabled"
            elif not can_transfer(customer, ctx, target=target):
                if ctx.role == MANAGER and target.dept_id != ctx.dept_id:
                    reason = "跨部门：部门经理只能移交给本部门接收人"
                    conflict_kind = "cross_dept"
                else:
                    reason = "越权：接收人不在当前操作人的移交范围"
                    conflict_kind = "unauthorized"

        rows.append({
            "id": customer.id,
            "customer_no": customer.customer_no,
            "name": customer.name,
            "owner_id": customer.owner_id,
            "owner_name": (
                customer.owner_name
                or (customer.owner.real_name if customer.owner else None)
                or "—"
            ),
            "dept_name": customer.dept.name if customer.dept else "—",
            "stage": customer.stage or "—",
            "pool_status": customer.pool_status,
            "pool_label": _batch_pool_label(customer.pool_status),
            "coowner_count": len(coowner_ids),
            "coowner_ids": coowner_ids,
            "conflict_kind": conflict_kind,
            "reason": reason,
            "can_execute": reason is None,
        })
    return rows


def _batch_receiver_candidates(ctx, preview_rows):
    """接收人候选：经理限本部门；GM/超管跨部门；排除所选客户原负责人。"""
    owner_ids = {
        row["owner_id"] for row in preview_rows if row.get("owner_id")
    }
    users = repo.active_users()
    if ctx.role == MANAGER:
        users = [user for user in users if user.dept_id == ctx.dept_id]
    users = [user for user in users if user.id not in owner_ids]

    def sort_key(user):
        coowner_hits = sum(
            1 for row in preview_rows
            if user.id in row.get("coowner_ids", set())
        )
        return (-coowner_hits, user.real_name or user.username or "")

    return sorted(users, key=sort_key)


def _clean_batch_service_reason(reason):
    """去掉服务逐条结果中的异常类名前缀，页面只展示业务原因。"""
    text = (reason or "").strip()
    if ":" not in text:
        return text
    prefix, detail = text.split(":", 1)
    if prefix.endswith("Error"):
        return detail.strip()
    return text


def _batch_result_from_preview(row):
    return {
        "id": row["id"],
        "customer_no": row.get("customer_no"),
        "customer_name": row.get("name"),
        "owner_name": row.get("owner_name"),
        "dept_name": row.get("dept_name"),
        "ok": False,
        "reason": row.get("reason") or "",
    }


def _execute_batch_transfer(preview_rows, target, *, reason, note):
    """按原负责人分组调用既有服务，并汇总为所选顺序的逐条结果。"""
    results = {
        row["id"]: _batch_result_from_preview(row) for row in preview_rows
    }
    groups = {}
    for row in preview_rows:
        if row.get("can_execute"):
            groups.setdefault(row.get("owner_id"), []).append(row["id"])

    for owner_id, customer_ids in groups.items():
        owner = db.session.get(User, owner_id) if owner_id else None
        if owner is None:
            for cid in customer_ids:
                results[cid]["reason"] = "原负责人不存在，无法批量移交"
            continue
        try:
            outcome = flow.batch_transfer_detailed(
                owner,
                target,
                actor=current_user,
                reason=reason,
                customer_ids=customer_ids,
                note=note,
            )
        except ScopeViolationError as exc:
            for cid in customer_ids:
                results[cid]["reason"] = f"越权：{exc}"
            continue
        except flow.TransferError as exc:
            for cid in customer_ids:
                results[cid]["reason"] = str(exc)
            continue

        for item in outcome.items:
            result = results.get(item.customer_id)
            if result is None:
                continue
            result.update({
                "customer_no": item.customer_no or result.get("customer_no"),
                "customer_name": (
                    item.customer_name or result.get("customer_name")
                ),
                "ok": item.ok,
                "reason": _clean_batch_service_reason(item.reason),
            })

    ordered = [results[cid] for cid in results]
    for item in ordered:
        item["status_label"] = "成功" if item["ok"] else "失败"
    return ordered


@bp.route("/crm/transfer/batch", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def transfer_batch():
    """五步批量移交：选择 → 接收人 → 冲突预览 → 原因 → 逐条结果。"""
    _guard()
    ctx = build_permission_context(current_user)
    if ctx.role not in (MANAGER, GM, SUPER):
        abort(403)

    values = request.form if request.method == "POST" else request.args
    customer_ids = _batch_ids_from_values(values)
    target_id = values.get("to_user_id", type=int)
    target = db.session.get(User, target_id) if target_id else None
    preview_rows = _batch_preview_rows(ctx, customer_ids, target)
    candidates = _batch_receiver_candidates(ctx, preview_rows)

    wizard_step = 3 if target_id else 1
    preview_ready = bool(target_id)
    results = None
    success_count = 0
    failure_count = 0
    form_error = ""

    if request.method == "POST":
        action = (request.form.get("action") or "execute").strip().lower()
        if action == "preview":
            wizard_step = 3
        else:
            reason_raw = (request.form.get("reason") or "").strip()
            note = (request.form.get("note") or "").strip()
            reason = pool_rules.normalize_optional_reason(
                reason_raw, pool_rules.TRANSFER_REASONS
            )
            errors = []
            if not customer_ids:
                errors.append("没有可移交的客户，请先从客户列表勾选")
            if not reason_raw or reason is None:
                errors.append("请选择字典内的移交原因")
            if not note:
                errors.append("请填写移交备注，便于交接复盘")
            if target is None:
                errors.append("请选择有效的接收人")
            if request.form.get("confirm") != "1":
                errors.append("请勾选二次确认后再提交")

            if errors:
                form_error = "；".join(errors)
                wizard_step = 4 if customer_ids else 1
            else:
                results = _execute_batch_transfer(
                    preview_rows, target, reason=reason, note=note
                )
                success_count = sum(1 for item in results if item["ok"])
                failure_count = len(results) - success_count
                wizard_step = 5

    selected_ids_text = ",".join(str(cid) for cid in customer_ids)
    return render_template(
        BATCH_TRANSFER_TEMPLATE,
        preview_rows=preview_rows,
        candidates=candidates,
        selected_ids=customer_ids,
        selected_ids_text=selected_ids_text,
        target=target,
        reason_items=pool_rules.transfer_reason_items(),
        wizard_step=wizard_step,
        preview_ready=preview_ready,
        results=results,
        success_count=success_count,
        failure_count=failure_count,
        form_error=form_error,
    )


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


@bp.route("/crm/transfer-requests")
@login_required
@module_permission("customer", "view")
def transfer_request_list():
    """经理审批列表：本部门待审批移交申请。"""
    _guard()
    ctx = build_permission_context(current_user)
    if ctx.role not in (MANAGER, GM, SUPER):
        abort(403)
    rows = (
        transfer_requests.pending_for(current_user)
        .order_by(CustomerTransferRequest.created_at.asc(),
                  CustomerTransferRequest.id.asc())
        .all()
    )
    return render_template(
        "crm_transfer_requests.html",
        rows=rows,
        can_approve_ids={
            row.id for row in rows
            if transfer_requests.can_decide(row.customer, current_user)
        },
        reason_names=pool_rules.TRANSFER_REASONS,
    )


@bp.route("/crm/transfer-requests/<int:rid>/withdraw", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def withdraw_transfer_request(rid):
    """申请人撤回自己的 pending 移交申请。"""
    _guard()
    row = db.session.get(CustomerTransferRequest, rid)
    if row is None:
        abort(404)
    cid = row.customer_id
    try:
        transfer_requests.withdraw(row, current_user)
    except transfer_requests.TransferRequestError as exc:
        if exc.permission:
            abort(403)
        flash(str(exc), "error")
    else:
        flash("移交申请已撤回，客户归属保持不变", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/crm/transfer-requests/<int:rid>/decide", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def decide_transfer_request(rid):
    """部门经理/GM/超管确认或驳回客户移交申请。"""
    _guard()
    decision = (
        request.form.get("decision")
        or request.form.get("action")
        or ""
    ).strip().lower()
    if decision not in ("approve", "reject"):
        abort(400)
    row = db.session.get(CustomerTransferRequest, rid)
    if row is None:
        abort(404)
    try:
        transfer_requests.decide(
            row,
            approved=decision == "approve",
            actor=current_user,
            note=(
                request.form.get("decision_note")
                or request.form.get("note")
                or ""
            ).strip(),
        )
    except transfer_requests.TransferRequestError as exc:
        if exc.permission:
            abort(403)
        flash(str(exc), "error")
    else:
        flash("移交申请已通过，客户归属已更新"
              if decision == "approve" else "移交申请已驳回，客户归属保持不变",
              "success")
    return redirect(url_for("crm.transfer_request_list"))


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


@bp.route("/crm/release-requests/<int:rid>/withdraw", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def withdraw_release(rid):
    """申请人撤回自己待审批的释放申请：pending→cancelled。

    只有申请人本人可以撤回；经理审批页只查 pending，撤回后不再出现在队列里，
    但操作日志与申请行本身保留，可追溯。
    """
    _guard()
    row = db.session.get(CustomerReleaseRequest, rid)
    if row is None:
        abort(404)
    if row.applicant_id != getattr(current_user, "id", None):
        abort(403)
    try:
        release_service.withdraw(row, actor=current_user)
    except release_service.ReleaseError as exc:
        if exc.permission:
            abort(403)
        flash(str(exc), "error")
    else:
        flash("释放申请已撤回，客户归属保持不变", "success")
    return redirect(url_for("customers.customer_detail", cid=row.customer_id))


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


# -------------------------------------------------------------- 客户看板

@bp.route("/crm/board")
@login_required
@module_permission("customer", "view")
def board():
    """客户看板（V1.3 §8.3 表 8-2 / D55）：数据范围与口径全在服务层。

    路由只做权限转发、参数校验与响应组装：业务指标的取数与聚合统一走
    ``services.crm_stats_service.board_stats``（内部经统一数据范围函数
    ``customer_query`` 取可见客户，AGENTS §2.4 / R5-6）。模板不写业务口径。

    「认领后成交窗口」是看板筛选（query 参数 ``claim_window``：空 = 不限 /
    30 / 60 / 90 / 180 天）；合法性由 ``crm_stats_service.parse_claim_window``
    单点判定，非法值按「不限」处理，不再从系统设置读取。

    P2-07：本页只保留业务指标；健康度规则配置入口已迁到
    「系统设置 → 客户维护设置」，看板不再注入任何规则配置上下文。
    """
    _guard()
    claim_window = crm_stats.parse_claim_window(request.args.get("claim_window"))
    data = crm_stats.board_stats(current_user, deal_window_days=claim_window)
    return render_template("crm_board.html", **data)


@bp.route("/crm/health/dimensions/add", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def health_dimension_add():
    """客户维护设置中新增健康度维度（P2-07 已从看板迁入）。"""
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
    return redirect(url_for("settings.crm_settings"))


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
    return redirect(url_for("settings.crm_settings"))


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
    return redirect(url_for("settings.crm_settings"))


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


def _world_map_params():
    """世界模式的筛选与国家选择（权限与数据范围仍在服务层强制）。"""
    return {
        "stage": (request.args.get("stage") or "").strip(),
        "customer_type": (request.args.get("type") or "").strip(),
        "biz_segment": (request.args.get("biz_segment") or "").strip(),
        "dept_id": request.args.get("dept_id", type=int),
        "country": (request.args.get("country") or "").strip(),
    }


@bp.route("/crm/map")
@login_required
@module_permission("customer", "view")
def map_page():
    """客户分布地图（ECharts）：按登录人数据范围聚合并支持省市/部门/主负责人下钻。

    0029：右上角「全国 / 世界」切换——世界模式按国际客户的国家/地区标注数量
    （不用颜色浓度），入口与数据接口共用同一权限守卫。
    """
    _guard()
    if (request.args.get("mode") or "").strip() == "world":
        data = map_svc.build_world_data(current_user, **_world_map_params())
    else:
        data = map_svc.build_map_data(current_user, **_map_params())
    return render_template("crm_map.html", initial_data=data)


@bp.route("/crm/map/data")
@login_required
@module_permission("customer", "view")
def map_data():
    """客户分布地图 JSON 接口：供筛选切换与下钻异步拉取。

    ``mode=world``：国际客户按国家聚合（0029 世界模式）。
    """
    _guard()
    if (request.args.get("mode") or "").strip() == "world":
        return jsonify(map_svc.build_world_data(
            current_user, **_world_map_params()))
    return jsonify(map_svc.build_map_data(current_user, **_map_params()))


# -------------------------------------------------------------- 客户关系智能体

@bp.route("/crm/assistant")
@login_required
@module_permission("assistant", "view")
def assistant_page():
    """智能体入口：只在该账号可见范围回答问题。"""
    _guard()
    _agent_guard()
    from services import ai_gateway
    from services import ai_chat_history_service as chat_history
    selected = None
    sid = request.args.get("session", type=int)
    if sid:
        selected = chat_history.get_session(current_user.id, sid)
        if selected is None:
            abort(404)
    # 示例问题里的天数取系统配置（R5-3 默认 30），不在模板里写死数字（D58）
    return render_template("crm_assistant.html", ready=ai_gateway.available(),
                           stale_days=recycle.stale_days(),
                           sessions=chat_history.list_sessions(current_user.id),
                           selected=selected,
                           selected_id=selected.id if selected else None,
                           initial_session=(
                               chat_history.serialize_session(selected)
                               if selected else None))


@bp.route("/crm/assistant/message", methods=["POST"])
@login_required
@module_permission("assistant", "view")
def assistant_message():
    """智能体问答：只走白名单工具，身份只认 session。"""
    _guard()
    _agent_guard()  # §12.5：未授权直接 403，不产生模型调用与费用
    from flask import jsonify
    from services import crm_agent_service as agent
    from services import ai_chat_history_service as chat_history
    from utils.ai_ocr import AiError

    message = (request.form.get("message") or "").strip()
    if not message:
        return jsonify(ok=False, error="请输入问题。")
    import json
    session_row = None
    raw_sid = (request.form.get("session_id") or "").strip()
    if raw_sid:
        if not raw_sid.isdigit():
            return jsonify(ok=False, error="历史会话不存在或无权访问"), 404
        session_row = chat_history.get_session(current_user.id, int(raw_sid))
        if session_row is None:
            return jsonify(ok=False, error="历史会话不存在或无权访问"), 404
    try:
        if session_row is not None:
            # 已保存会话：上下文只认数据库里的该会话消息，不信任前端补传的历史。
            history = chat_history.history_for_model(session_row)
        else:
            history = json.loads(request.form.get("history") or "[]")
            if not isinstance(history, list):
                history = []
    except (ValueError, TypeError):
        history = []
    meta = {}
    try:
        reply = agent.chat(message, history=history, meta=meta)
    except AiError as exc:
        return jsonify(ok=False, error=str(exc))
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=f"智能体调用失败：{exc}")
    if session_row is not None:
        chat_history.append_turn(session_row, message, reply)
    write_log("客户关系智能体", "客户", None, message[:120],
              operator=current_user.real_name or current_user.username)
    db.session.commit()
    return jsonify(ok=True, reply=reply,
                   session_id=session_row.id if session_row is not None else None)


@bp.route("/crm/assistant/sessions", methods=["POST"])
@login_required
@module_permission("assistant", "view")
def assistant_session_save():
    """手动保存当前对话：默认不保存，只有本接口才创建历史会话。"""
    _guard()
    _agent_guard()
    from services import ai_chat_history_service as chat_history

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = request.form.to_dict(flat=True)
    raw_messages = payload.get("messages")
    if isinstance(raw_messages, str):
        import json
        try:
            raw_messages = json.loads(raw_messages)
        except (ValueError, TypeError):
            raw_messages = []
    try:
        session_row = chat_history.create_session(
            current_user.id, raw_messages, title=payload.get("title"))
    except chat_history.ChatHistoryError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    data = chat_history.serialize_session(session_row)
    write_log("保存智能助手对话", "智能助手", session_row.id,
              f"保存 {len(data['messages'])} 条消息")
    db.session.commit()
    return jsonify(ok=True, session=data)


@bp.route("/crm/assistant/sessions/<int:sid>/delete", methods=["POST"])
@login_required
@module_permission("assistant", "view")
def assistant_session_delete(sid):
    """逻辑删除当前用户自己的历史会话。"""
    _guard()
    _agent_guard()
    from services import ai_chat_history_service as chat_history

    session_row = chat_history.get_session(current_user.id, sid)
    if session_row is None:
        abort(404)
    title = session_row.title
    chat_history.delete_session(session_row)
    write_log("删除智能助手对话", "智能助手", sid, f"删除会话「{title}」")
    db.session.commit()
    flash("历史会话已删除", "success")
    return redirect(url_for("crm.assistant_page"))


@bp.route("/crm/assistant/export.md", methods=["POST"])
@login_required
@module_permission("assistant", "view")
def assistant_export_markdown():
    """把当前对话导出为 Markdown（不保存未保存的对话）。"""
    _guard()
    _agent_guard()
    from services import ai_chat_history_service as chat_history

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = request.form.to_dict(flat=True)
    session_row = None
    raw_sid = str(payload.get("session_id") or "").strip()
    if raw_sid:
        if not raw_sid.isdigit():
            return jsonify(ok=False, error="历史会话不存在或无权访问"), 404
        session_row = chat_history.get_session(current_user.id, int(raw_sid))
        if session_row is None:
            return jsonify(ok=False, error="历史会话不存在或无权访问"), 404
    if session_row is not None:
        title = session_row.title
        raw_messages = [
            {
                "role": m.role,
                "content": m.content,
                "created_at": (m.created_at.strftime("%Y-%m-%d %H:%M:%S")
                               if m.created_at else ""),
            }
            for m in session_row.messages
        ]
    else:
        title = payload.get("title") or ""
        raw_messages = payload.get("messages")
        if isinstance(raw_messages, str):
            import json
            try:
                raw_messages = json.loads(raw_messages)
            except (ValueError, TypeError):
                raw_messages = []
    try:
        markdown = chat_history.render_markdown(
            title, raw_messages,
            user_name=current_user.real_name or current_user.username)
    except chat_history.ChatHistoryError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    resp = Response(markdown, mimetype="text/markdown; charset=utf-8")
    resp.headers["Content-Disposition"] = (
        f'attachment; filename="ai-chat-{stamp}.md"')
    return resp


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
