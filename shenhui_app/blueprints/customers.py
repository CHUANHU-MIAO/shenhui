"""客户维护表现层：接参数、调服务、渲染模板/跳转。业务规则见 domain/services。"""
import json
import time
from datetime import date, datetime, timedelta

from flask import (Blueprint, abort, current_app, flash, jsonify, make_response,
                   redirect, render_template, request, send_file, session,
                   url_for)
from flask_login import current_user, login_required

from config import CUSTOMER_TYPES
from decorators import module_permission, is_super_admin
from repositories import customer_repo as repo
from domain import customer as rules
from domain.context import GM, MANAGER, STAFF, SUPER
from services import customer_service as svc
from services import customer_coowner_edit as coowner_edit
from services import customer_delete_service as delete_svc
from services import customer_import_service as import_svc
from services import customer_import_job_service as import_job_svc
from services import customer_relation_service as relation_svc
from services import customer_followup_plan_service as followup_plan_svc
from services import customer_transfer_request_service as transfer_request_svc
from services import custom_field_service
from services import customer_timeline_service as timeline_svc
from utils import customer_excel
from utils.context_factory import build_permission_context
from extensions import db
from utils.customer_scope import (PUBLIC_DETAIL_DENIED_MESSAGE, can_view_full_archive,
                                  visible_customer_query, customer_visible_or_404,
                                  in_scope, crm_mode, role_of,
                                  can_edit_customer, can_write_followup,
                                  can_transfer,
                                  can_export_customer, can_export_customers,
                                  can_delete_customer, customer_export_query,
                                  export_scope_label)
from utils.release_scope import can_apply_release, can_direct_release
from utils.attachments import save_attachment, save_form_files, attachments_for

bp = Blueprint("customers", __name__)

FORM_FIELDS = [
    "customer_no", "name", "credit_code", "tax_no", "type", "stage",
    "industry", "region", "region_code",
    # 0032 产品大类（2026-12-16）：只作客户分类筛分选项（客户答复 §三-10），
    # 不作为成交统计口径；后续合同功能上线再考虑与成交记录映射。
    "product_category",
    # 市场维度：国内/国际由国别派生（2026-12-18 起取消国际客户勾选框）。
    "market", "country",
    "level", "status", "owner_id", "dept_id", "address", "remark",
    # R1-6：建档即判「成交」时必须同时提交成交日期与判定依据（服务端强制校验）。
    # 当前 customer_form.html 还没有这两个控件（该模板不在本波允许修改的清单内），
    # 先把提交键接进来，避免"表单能传但被 form_data 丢掉"的假缺口。
    "deal_date", "basis",
    # 建档即录主联系人电话：D30 的「联系电话」查重维度需要有输入源
    # （电话存在主联系人上，customers 表没有 phone 列）。
    "contact_name", "contact_phone", "contact_wechat", "contact_other",
    # R4-3：命中提示级相似客户时，必须填写主体关系说明方可保存。
    "relation_note",
]
# std_name / pool_status 由服务端派生，刻意不在此列：不接受表单直接输入。


def form_data():
    data = {k: (request.form.get(k) or "").strip() for k in FORM_FIELDS}
    data["owner_id"] = int(data["owner_id"]) if data["owner_id"].isdigit() else None
    data["dept_id"] = int(data["dept_id"]) if data["dept_id"].isdigit() else None
    # 双身份开关：表单没勾即 False（服务层据此解除关联）
    data["also_supplier"] = request.form.get("also_supplier") == "1"
    # 2026-12-18 产品大类：表单是否已确认「把新填的产品大类加入字段选项」
    data["confirm_add_product_category"] = (
        request.form.get("confirm_add_product_category") == "1")
    # 兼容旧缓存表单（旧页面仍可能提交 international）：新表单不渲染该勾选框，
    # market 由 country 在服务层派生。只有旧页面显式带键时才透传。
    if "international" in request.form:
        data["international"] = request.form.get("international") == "1"
    # A4 二次确认标记：表单路径恒定带上这个键（未勾选为空），服务层据此拦截
    # 关键字段变更；直接调用服务的旧调用方不带该键，行为不变。
    data["confirm"] = "1" if request.form.get("confirm") == "1" else ""
    # 自定义字段（键名 cf_0001 形式）原样带上，由服务层按字段定义校验与清洗
        # 复审 P1-10：多选字段是复选框组（同名多值），items() 只取到 hidden 空值——
    # 改用 getlist 收集 dict-of-lists；clean_values 对 multi_select 取列表，其余取首值
    data["__custom__"] = {k: request.form.getlist(k) for k in request.form if k.startswith("cf")}
    return data


# --------------------------------------------------------------- 范围级授权（D41）
#
# AGENTS §2.3：权限必须服务端强制校验，前端隐藏按钮不构成权限控制。
# 本模块的写路由过去只校验「模块矩阵 + 可见性」，从未做范围级授权，于是
# utils/customer_scope.py 的 can_edit_customer / can_write_followup 全仓零调用（D41）：
# 协办人可编辑客户主数据，并能借通用编辑改写 owner_id 完成归属窃取。
# 现在所有会写入客户主体或从属数据的路由都必须先过这里：
#   * 越权一律 403；
#   * 判定发生在任何落库动作之前（禁止先写库再报错）；
#   * ctx 统一由 utils.context_factory.build_permission_context 构造。
AUTHZ_DENIED = "无权操作该客户"
# 导出被拒时的统一提示（D98：私有客户能查看就能导出；公共池仅 GM/超管）
EXPORT_DENIED = "无权导出客户档案（D98：私有客户能查看就能导出；公共池仅总经理/超管）"


def authz_context():
    """一次请求解析一次权限上下文（角色 / 部门 / 归属 / 协办 / 授权点）。"""
    return build_permission_context(current_user)


def _scope_allowed(customer, checker):
    """范围级授权判定：checker 取 utils.customer_scope 的业务动作函数。"""
    ctx = authz_context()
    if ctx.role == SUPER:
        # 【2026-12-08 客户裁定】超管参与业务、拥有最高权限、不受部门限制，
        # 含删除客户。V1.3 line 364-365 对系统管理员职责的限定与 R1-10「客户删除
        # 仅限管理员」的原文冲突按本裁定收口：超管在本模块与其它角色同权
        # （且不受部门限制），不再是"过渡直通"，也不需要再收口。
        # 归属改写另有 R1-8 硬拦截，超管同样拦得住（见 test_edit_authz.test_08）。
        return True
    return bool(checker(customer, ctx))


def require_edit_scope(customer):
    """编辑客户**从属数据**（联系人 / 附件 / 自定义字段值）前的强制授权。

    依据 V1.3 表 3-3「编辑客户」：销售员工仅本人主负责、部门经理本部门、
    总经理全部；协办人不得改客户档案及其从属数据 —— 与 can_edit_customer 一致。

    A3 例外（2026-12-09 客户裁定）：协办人对**客户业务字段**的字段级编辑权
    由 ``edit_customer`` 单独放行（白名单见 ``services/customer_coowner_edit.py``），
    **不**放宽本函数 —— 联系人 / 自定义字段值等从属数据仍用本函数严格判定，
    协办人一律 403。因此本函数保持原口径不变。
    """
    if not _scope_allowed(customer, can_edit_customer):
        abort(403, description=AUTHZ_DENIED)


def coowner_can_edit(customer) -> bool:
    """A3：当前用户是否可进入该客户的**协办人业务字段编辑**通道。

    仅在「非主负责/GM/经理编辑权、但确为有效协办人」时为真；返回真不代表全部
    字段可改 —— 字段级白名单在 ``edit_customer`` 里用 ``filter_coowner_update``
    强制（服务端，前端隐藏控件不算数）。
    """
    ctx = authz_context()
    if ctx.role != STAFF:
        return False
    if ctx.user_id is None:
        return False
    return coowner_edit.is_active_coowner(customer, ctx.user_id)


def require_followup_scope(customer):
    """写进展前的强制授权（跟进记录及其附件）。

    依据 V1.3 R5-2「主负责人与协办人均可填写进展」，此处必须用
    can_write_followup：协办人应当通过，不能被 can_edit_customer 挡在跟进之外。
    """
    if not _scope_allowed(customer, can_write_followup):
        abort(403, description=AUTHZ_DENIED)


def can_attach_scope(customer):
    """附件上传授权（客户档案附件 / 跟进附件）。

    依据 V1.3 表 3-2：主负责人与协办人均可「上传附件」；允许的角色集合与
    can_write_followup（主负责 / 协办 / 本部门经理 / 总经理）完全一致。
    customer_scope.py 没有独立的附件判定函数且本波不允许改该文件，
    故复用并在此显式写明语义来源。
    """
    return _scope_allowed(customer, can_write_followup)


def render_form(customer=None, data=None, confirm_key_change=False,
                relation_preview=None, relation_error=None):
    from services import custom_field_service
    from services import product_category_service
    data = dict(data or {})
    # 编辑时把主联系人回填到表单（建档/编辑页的联系人字段，D30 电话查重的输入源）
    if customer is not None and "contact_phone" not in data:
        primary = svc._primary_contact(customer)
        if primary is not None:
            data["contact_name"] = primary.name or ""
            data["contact_phone"] = primary.phone or ""
            data["contact_wechat"] = primary.wechat or ""
            data["contact_other"] = primary.other_contact or ""
    get = lambda key, default="": data.get(key, getattr(customer, key, None) or default)
    # 国别回显：新表单默认中国；编辑旧国内客户（country 为空）也回显中国；
    # 历史国际客户未标国别的保持空，提醒补选。
    from services import country_service
    if data.get("country"):
        country_value = data["country"]
    elif customer is not None and (
            "country" not in data
            or ((customer.market or "") == "国际"
                and not (customer.country or "").strip())):
        country_value = country_service.customer_country_value(customer)
    else:
        country_value = "中国"
    prefix = f"KH-{date.today().year}-"
    from services import party_service
    linked = party_service.supplier_of(customer) if customer else None
    checked = data["also_supplier"] if "also_supplier" in data else bool(linked)
    users = repo.active_users()
    owner_users = svc.assignable_owner_users(current_user) if customer is None else []
    # R1-8：归属（owner_id / dept_id）只能经移交流程变更，编辑表单只做只读展示，
    # 因此这里把当前归属渲染成文本，不再下发可提交的归属控件。
    owner_label = ""
    if customer is not None:
        owner_label = customer.owner_name or next(
            (u.real_name for u in users if u.id == customer.owner_id), "")
        if not owner_label and customer.owner_id:
            owner_label = f"#{customer.owner_id}"
    dept_label = customer.dept.name if (customer is not None and customer.dept) else ""
    # A3：协办人编辑态 —— 只白名单字段可编辑，其余 render 为只读（模板据此收口）。
    coowner_mode = bool(customer is not None and coowner_can_edit(customer))
    product_category_current = (
        (customer.product_category or "") if customer is not None else "")
    return render_template(
        "customer_form.html",
        customer=customer,
        form=data,
        get=get,
        types=CUSTOMER_TYPES,
        stages=svc.CUSTOMER_STAGES,
        confirm_key_change=confirm_key_change,
        coowner_mode=coowner_mode,
        coowner_editable_fields=coowner_edit.COOWNER_EDITABLE_FIELDS,
        users=users,
        owner_users=owner_users,
        depts=repo.active_depts(),
        owner_label=owner_label,
        dept_label=dept_label,
        linked_supplier=linked,
        also_supplier_checked=checked,
        cf_fields=custom_field_service.form_fields(),
        cf_values=custom_field_service.values_of("customer", customer.id) if customer else {},
        default_no=rules.next_customer_no(repo.numbers_with_prefix(prefix)),
        # §13 关联客户（F7-1/F7-2）：入口只在**已建档**的编辑页出现
        relation_entry=bool(customer) and relation_entry_allowed(customer),
        relation_max=relation_svc.max_active_relations(),
        relation_count=relation_svc.count_active(customer) if customer else 0,
        relation_preview=relation_preview,
        relation_error=relation_error,
        country_value=country_value,
        product_category_data=product_category_service.picker_data(
            product_category_current),
    )


# ------------------------------------------------------- §13 客户关联关系（W4c）
#
# 入口挂在客户编辑界面（F7-1），卡片挂在详情页右下角（F7-3）。
# 权限全部由 services/customer_relation_service + utils/customer_scope 服务端强制，
# 本层只做参数校验、权限转发（403）与响应组装（AGENTS §2.2/§2.3）。

def relation_entry_allowed(customer) -> bool:
    """编辑页是否展示「关联客户」入口（纯观感；服务端仍独立判定）。

    依据 R7-4：同一主负责人的两客户→该主负责人、同部门→部门经理、跨部门→总经理；
    超管不受部门限制（2026-12-08 客户裁定：超管参与业务、拥有最高权限），
    与 ``utils.customer_scope.can_create_relation`` 同口径放行。
    """
    if customer is None:
        return False
    ctx = authz_context()
    if ctx.role in (SUPER, GM):
        return True
    if ctx.role == MANAGER:
        return customer.dept_id == ctx.dept_id
    if ctx.role == STAFF:
        return customer.owner_id == ctx.user_id
    return False


def _relation_or_404(cid, rid):
    """取关联行并校验它确实挂在本客户名下（不匹配一律 404，避免越权操作他人关系）。"""
    from models import CustomerRelation
    relation = db.session.get(CustomerRelation, rid)
    if relation is None:
        abort(404)
    if cid not in (relation.customer_a_id, relation.customer_b_id):
        abort(404)
    return relation


def _relation_permission_403(error):
    """权限不足一律 403（服务端强制；前端隐藏按钮不构成权限控制）。"""
    abort(403, description=str(error) or "无权操作该客户关联")


@bp.route("/customers/<int:cid>/relations/search")
@login_required
@module_permission("customer", "view")
def relation_search(cid):
    """F7-1：关联客户可搜索下拉框的数据源。

    按名称 / 税号检索，**只返回当前操作人可见范围内**的私有客户
    （复用统一数据范围函数；查询在 SQL 层过滤，不在前端收窄）。
    """
    customer = customer_visible_or_404(cid)
    keyword = (request.args.get("q") or "").strip()
    limit = request.args.get("limit", 20, type=int) or 20
    rows = relation_svc.search_customers(
        authz_context(), keyword, exclude_id=customer.id, limit=limit)
    return jsonify({"data": [{
        "id": row.id,
        "name": row.name,
        "customer_no": row.customer_no,
        "region": row.region or "",
        "tax_no": row.tax_no or "",
    } for row in rows]})


@bp.route("/customers/<int:cid>/relations", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def relation_create(cid):
    """F7-2 / R7-3：先预览（本客户 — 关系 — 关联客户），确认后才落库。

    第二次提交（``confirmed=1``）才走写入；第一次只做服务端校验并回显预览，
    **不落库**。取消即离开，同样不落库。
    """
    from models import Customer
    customer = customer_visible_or_404(cid)
    other_id = request.form.get("other_id", type=int)
    desc = (request.form.get("relation_desc") or "").strip()
    confirmed = request.form.get("confirmed") == "1"
    other = db.session.get(Customer, other_id) if other_id else None
    if other is None:
        # 不存在 / 已删除 / 非法 id 一律同一句话，不泄露档案是否存在
        flash("请选择系统内已有的关联客户（V1.3 R7-2）", "error")
        return render_form(customer=customer)
    try:
        if not confirmed:
            preview = relation_svc.preview_relation(customer, other, desc, current_user)
            return render_form(customer=customer, relation_preview=preview)
        relation_svc.create_relation(customer, other, desc, current_user, confirmed=True)
    except relation_svc.RelationPermissionError as e:
        _relation_permission_403(e)
    except relation_svc.RelationError as e:
        flash(str(e), "error")
        return render_form(customer=customer, relation_error=str(e))
    flash(f"已建立与「{other.name}」的关联（一条记录，双方卡片互见）", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/relations/<int:rid>/remove", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def relation_remove(cid, rid):
    """F7-5：按建立时的同一权限规则解除，双方卡片同时移除，写操作日志。"""
    customer = customer_visible_or_404(cid)
    relation = _relation_or_404(cid, rid)
    try:
        relation_svc.remove_relation(relation, current_user)
    except relation_svc.RelationPermissionError as e:
        _relation_permission_403(e)
    except relation_svc.RelationError as e:
        flash(str(e), "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    flash("关联已解除（双方卡片同时移除，已写操作日志）", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/relations/<int:rid>/desc", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def relation_update_desc(cid, rid):
    """R7-7：关系描述变更写操作日志（含原值、新值）。"""
    customer = customer_visible_or_404(cid)
    relation = _relation_or_404(cid, rid)
    desc = (request.form.get("relation_desc") or "").strip()
    try:
        relation_svc.update_relation_desc(relation, desc, current_user)
    except relation_svc.RelationPermissionError as e:
        _relation_permission_403(e)
    except relation_svc.RelationError as e:
        flash(str(e), "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    flash("关系描述已更新（已写操作日志）", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/relations/<int:rid>/open")
@login_required
@module_permission("customer", "view")
def relation_open(cid, rid):
    """F7-4 / A-13.1 / A-13.2：点「查看详情」再走一次归属校验。

    有权 → 跳关联客户档案；无权 → **停留在卡片**（重定向回本客户详情页）并给
    **同一句**提示；记录不存在 / 不属于本客户 / 对方已失效 / 对方越权四种情况
    响应完全一致，不暴露其他记录是否存在。
    """
    customer = customer_visible_or_404(cid)
    from models import CustomerRelation
    relation = db.session.get(CustomerRelation, rid)
    other, error = relation_svc.detail_target(relation, customer, authz_context())
    if error:
        flash(relation_svc.DETAIL_DENIED_MESSAGE, "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    return redirect(url_for("customers.customer_detail", cid=other.id))


def _save_files_for(customer):
    """附件回调：由服务在事务中调用，保持写入顺序与日志一致。"""
    return save_form_files(
        "customer", customer.id, current_user.id,
        customer.dept.name if customer.dept else None,
    )



def _parse_iso_date(raw):
    """解析 ``YYYY-MM-DD``；空值或非法值返回 ``None``（列表按"忽略"处理）。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _positive_int(raw):
    """只接受正整数（``0`` / 负数 / 小数 / 非数字一律视为非法）。"""
    raw = (raw or "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return None


def _apply_customer_filters(query, args, *, include_stage=True):
    """客户列表/导出的统一筛选口径（q/type/stage/dept_id/region_code/...，AND）。

    只作为**收窄条件**叠加在调用方已构造的可见范围查询之后，不改变数据范围；
    非法值一律忽略，不报 500。

    新增（F1-2/F1-5）：
      * ``owner_id``：主负责人精确匹配（下拉只列当前可见范围内的负责人）；
      * ``updated_after``：``Customer.updated_at`` >= 该日 00:00；
      * ``stale_min``：停滞天数 >= N，按 ``last_followup_at``，从未跟进按创建时间。

    ``stale_min`` 与列表展示的停滞天数同源（``last_followup_at`` 由
    ``refresh_last_followup_times`` 按有效进展最大时间维护），导出复用本函数
    也会安全地按同一口径收窄。
    """
    from sqlalchemy import func, or_
    from models import Customer

    q = (args.get("q") or "").strip()
    ctype = (args.get("type") or "").strip()
    stage = (args.get("stage") or "").strip()
    region_code = (args.get("region_code") or "").strip()
    dept_raw = (args.get("dept_id") or "").strip()
    if q:
        query = query.filter(or_(
            Customer.name.ilike(f"%{q}%"), Customer.customer_no.ilike(f"%{q}%")))
    if ctype:
        query = query.filter(Customer.type == ctype)
    if include_stage and stage in svc.CUSTOMER_STAGES:
        query = query.filter(Customer.stage == stage)
    if region_code:
        query = query.filter(Customer.region_code == region_code)
    # 0029 市场维度筛选（国内/国际），非法值忽略
    market = (args.get("market") or "").strip()
    if market in ("国内", "国际"):
        query = query.filter(Customer.market == market)
    # 0032 产品大类筛选：只作客户分类筛分（客户答复 §三-10），不参与成交统计。
    product_category = (args.get("product_category") or "").strip()
    if product_category:
        query = query.filter(Customer.product_category == product_category)
    if dept_raw.isdigit():
        query = query.filter(Customer.dept_id == int(dept_raw))

    owner_id = _positive_int(args.get("owner_id"))
    if owner_id is not None:
        query = query.filter(Customer.owner_id == owner_id)

    updated_after = _parse_iso_date(args.get("updated_after"))
    if updated_after is not None:
        query = query.filter(
            Customer.updated_at >= datetime.combine(updated_after, datetime.min.time())
        )

    stale_min = _positive_int(args.get("stale_min"))
    if stale_min is not None:
        # 从未跟进按创建时间；两者都为空的行不参与比较（SQL 三值逻辑自动排除）。
        threshold = datetime.now() - timedelta(days=stale_min)
        query = query.filter(
            func.coalesce(Customer.last_followup_at, Customer.created_at) <= threshold
        )
    return query


def _latest_followup_map(customer_ids):
    """批量取每个客户**最近一条有效进展**（一条 SQL，禁止 N+1）。

    口径与 ``domain.customer.sort_followups`` 一致：按 ``follow_date`` 倒序，
    同日再用 ``created_at`` / ``id`` 倒序；``status`` 为 NULL 视为有效。
    用窗口函数 ``row_number()`` 按客户分区取首行（PostgreSQL 15，可移植）。
    """
    from sqlalchemy import func, or_
    from models import CustomerFollowup

    ids = list(customer_ids or [])
    if not ids:
        return {}
    ranked = (
        db.session.query(
            CustomerFollowup.id.label("followup_id"),
            func.row_number().over(
                partition_by=CustomerFollowup.customer_id,
                order_by=(
                    CustomerFollowup.follow_date.desc(),
                    CustomerFollowup.created_at.desc().nulls_last(),
                    CustomerFollowup.id.desc(),
                ),
            ).label("rn"),
        )
        .filter(
            CustomerFollowup.customer_id.in_(ids),
            or_(CustomerFollowup.status == rules.FOLLOWUP_ACTIVE,
                CustomerFollowup.status.is_(None)),
        )
        .subquery()
    )
    rows = (
        CustomerFollowup.query
        .join(ranked, CustomerFollowup.id == ranked.c.followup_id)
        .filter(ranked.c.rn == 1)
        .all()
    )
    return {row.customer_id: row for row in rows}


def _coowner_names_map(customer_ids):
    """批量取每个客户当前 active 协办人姓名（一条 SQL，禁止 N+1）。

    返回 ``{customer_id: [姓名, ...]}``，按加入时间升序；姓名缺失时回落
    ``username``，再回落 ``#用户ID``，保证列表不会出现空名。
    """
    from models import CustomerCoOwner, User

    ids = list(customer_ids or [])
    if not ids:
        return {}
    rows = (
        db.session.query(
            CustomerCoOwner.customer_id,
            CustomerCoOwner.user_id,
            User.real_name,
            User.username,
        )
        .join(User, User.id == CustomerCoOwner.user_id)
        .filter(
            CustomerCoOwner.customer_id.in_(ids),
            CustomerCoOwner.status == "active",
        )
        .order_by(
            CustomerCoOwner.customer_id.asc(),
            CustomerCoOwner.added_at.asc(),
            CustomerCoOwner.id.asc(),
        )
        .all()
    )
    result = {}
    for customer_id, user_id, real_name, username in rows:
        result.setdefault(customer_id, []).append(
            real_name or username or f"#{user_id}")
    return result


SAVED_VIEW_LIMIT = 20
SAVED_VIEW_FILTER_KEYS = (
    "scope", "q", "type", "stage", "dept_id", "region", "region_code",
    "owner_id", "updated_after", "stale_min", "market", "product_category",
)
SCOPE_LABELS = {
    "my": "我主负责",
    "coowner": "我协办",
    "dept": "本部门",
    "all": "当前可见全部",
}


def _default_customer_scope(role):
    if role in (GM, SUPER):
        return "all"
    if role == MANAGER:
        return "dept"
    return "my"


def _resolve_customer_scope(raw_scope, role):
    """Resolve an allowed scope without ever widening the visible query.

    Missing ``scope`` keeps the legacy role default (staff=my, manager=dept,
    GM/super=all). An explicitly unsupported value falls back to ``my``.
    Manager's ``all`` is deliberately normalized to ``dept``.
    """
    if raw_scope is None or str(raw_scope).strip() == "":
        return _default_customer_scope(role)

    value = str(raw_scope).strip().lower()
    if value == "my":
        return "my"
    if value == "coowner":
        return "coowner"
    if value == "dept" and role in (MANAGER, GM, SUPER):
        return "dept"
    if value == "all":
        if role in (GM, SUPER):
            return "all"
        if role == MANAGER:
            return "dept"
    return "my"


def _apply_customer_scope(query, scope):
    """Narrow a query that has already gone through visible_customer_query."""
    from models import Customer, CustomerCoOwner

    if scope == "my":
        return query.filter(Customer.owner_id == current_user.id)
    if scope == "coowner":
        coowned_ids = db.session.query(CustomerCoOwner.customer_id).filter(
            CustomerCoOwner.user_id == current_user.id,
            CustomerCoOwner.status == "active",
        )
        return query.filter(Customer.id.in_(coowned_ids))
    if scope == "dept":
        if current_user.dept_id is None:
            from sqlalchemy import false
            return query.filter(false())
        return query.filter(Customer.dept_id == current_user.dept_id)
    return query


def _clean_customer_filters(args, *, scope):
    """Return canonical filter state used by links, saved views and the form."""
    q = (args.get("q") or "").strip()
    ctype = (args.get("type") or "").strip()
    stage = (args.get("stage") or "").strip()
    dept_id = (args.get("dept_id") or "").strip()
    region = (args.get("region") or "").strip()
    region_code = (args.get("region_code") or "").strip()
    market = (args.get("market") or "").strip()
    owner_id = _positive_int(args.get("owner_id"))
    updated_after = _parse_iso_date(args.get("updated_after"))
    stale_min = _positive_int(args.get("stale_min"))
    product_category = (args.get("product_category") or "").strip()
    return {
        "scope": scope,
        "q": q,
        "type": ctype if ctype in CUSTOMER_TYPES else "",
        "stage": stage if stage in svc.CUSTOMER_STAGES else "",
        "dept_id": dept_id if dept_id.isdigit() else "",
        "region": region,
        "region_code": region_code,
        "market": market if market in ("国内", "国际") else "",
        "product_category": product_category,
        "owner_id": str(owner_id) if owner_id is not None else "",
        "updated_after": updated_after.isoformat() if updated_after else "",
        "stale_min": str(stale_min) if stale_min is not None else "",
    }


def _list_url(filters):
    values = {k: v for k, v in (filters or {}).items()
              if k in SAVED_VIEW_FILTER_KEYS and v not in (None, "")}
    return url_for("customers.list_customers", **values)


def _saved_view_params(filters):
    """Serialize only the whitelisted filter keys persisted for a saved view."""
    payload = {
        key: str((filters or {}).get(key) or "")
        for key in SAVED_VIEW_FILTER_KEYS
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _saved_view_filters(params):
    """Decode stored JSON into canonical filters, ignoring unknown/corrupt keys."""
    try:
        payload = json.loads(params or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return {
        key: str(payload.get(key) or "")
        for key in SAVED_VIEW_FILTER_KEYS
    }


def _saved_views_for_current_user():
    """Return the current user's persisted views, newest first."""
    from models import CustomerSavedView

    rows = (
        CustomerSavedView.query
        .filter_by(user_id=current_user.id)
        .order_by(
            CustomerSavedView.updated_at.desc(),
            CustomerSavedView.id.desc(),
        )
        .all()
    )
    result = []
    for row in rows:
        filters = _saved_view_filters(row.params)
        if filters is not None:
            result.append({"name": row.name, "filters": filters})
    return result


def _parse_customer_ids(args):
    """Parse repeated or comma-separated ids, retaining positive integers only."""
    values = args.getlist("ids") if hasattr(args, "getlist") else [args.get("ids")]
    result = []
    seen = set()
    for raw in values:
        for part in str(raw or "").split(","):
            part = part.strip()
            if not part.isdigit():
                continue
            value = int(part)
            if value > 0 and value not in seen:
                seen.add(value)
                result.append(value)
    return result


@bp.route("/customers/saved-views", methods=["POST"])
@login_required
@module_permission("customer", "view")
def save_customer_saved_view():
    """Save or overwrite one named filter view for the current database user."""
    from models import CustomerSavedView, User

    role = role_of(current_user)
    scope = _resolve_customer_scope(request.form.get("scope"), role)
    filters = _clean_customer_filters(request.form, scope=scope)
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("请输入筛选视图名称", "error")
        return redirect(_list_url(filters))
    if len(name) > 60:
        flash("筛选视图名称不能超过 60 个字符", "error")
        return redirect(_list_url(filters))

    # 锁当前用户行，串行化同一账号的“查重/计数/写入”，避免并发绕过 20 条上限。
    db.session.execute(
        db.select(User.id).where(User.id == current_user.id).with_for_update()
    ).scalar_one()
    existing = CustomerSavedView.query.filter_by(
        user_id=current_user.id, name=name
    ).first()
    params = _saved_view_params(filters)
    if existing is not None:
        existing.params = params
        existing.updated_at = datetime.now()
    else:
        count = CustomerSavedView.query.filter_by(
            user_id=current_user.id
        ).count()
        if count >= SAVED_VIEW_LIMIT:
            db.session.rollback()
            flash(
                f"每人最多保存 {SAVED_VIEW_LIMIT} 个筛选视图，请先删除不用的视图",
                "error",
            )
            return redirect(_list_url(filters))
        db.session.add(CustomerSavedView(
            user_id=current_user.id,
            name=name,
            params=params,
        ))
    db.session.commit()
    flash(f"筛选视图「{name}」已保存", "success")
    return redirect(_list_url(filters))


@bp.route("/customers/saved-views/delete", methods=["POST"])
@login_required
@module_permission("customer", "view")
def delete_customer_saved_view():
    """Delete one named filter view for the current user only."""
    from models import CustomerSavedView

    role = role_of(current_user)
    scope = _resolve_customer_scope(request.form.get("scope"), role)
    filters = _clean_customer_filters(request.form, scope=scope)
    name = (request.form.get("name") or "").strip()
    view = CustomerSavedView.query.filter_by(
        user_id=current_user.id, name=name
    ).first()
    if view is None:
        owned_by_other = CustomerSavedView.query.filter(
            CustomerSavedView.user_id != current_user.id,
            CustomerSavedView.name == name,
        ).first() is not None
        if owned_by_other:
            abort(403, description="只能删除自己的筛选视图")
        flash("筛选视图不存在或已被删除", "error")
    else:
        db.session.delete(view)
        db.session.commit()
        flash(f"筛选视图「{name}」已删除", "success")
    return redirect(_list_url(filters))


@bp.route("/customers")
@login_required
@module_permission("customer", "view")
def list_customers():
    """客户管理（2026-12-16 导航重组·资料管理视图，含建档/导入/导出全功能）。

    业务维护视图（/customers/maintenance）复用本逻辑，模板按请求路径
    区分：仅 /customers 自身渲染建档/导入/导出入口。
    """
    from flask import g
    g.manage_view = request.path == "/customers"
    from sqlalchemy import func
    from models import Customer, Dept, User
    role = role_of(current_user)
    scope = _resolve_customer_scope(request.args.get("scope"), role)
    filters = _clean_customer_filters(request.args, scope=scope)
    # 统一可见范围必须先于任何 scope/filter 条件；范围页签只能继续收窄。
    # 私有客户列表不混入公共池（公共池走 /crm/public），默认 include_public=False。
    visible_query = visible_customer_query(current_user, include_public=False)
    # 部门下拉选项：只列当前用户可见范围内实际出现的部门，避免暴露无权部门。
    # 在叠加任何筛选之前取，避免用户一筛选选项列表就跟着缩水。
    visible_dept_ids = [
        row[0] for row in visible_query.with_entities(Customer.dept_id)
        .filter(Customer.dept_id.isnot(None)).distinct().all()
    ]
    filter_depts = (
        Dept.query.filter(Dept.id.in_(visible_dept_ids)).order_by(Dept.sort).all()
        if visible_dept_ids else []
    )
    # 主负责人下拉：同样只列当前可见客户中出现过的负责人（不暴露范围外的人）。
    visible_owner_ids = [
        row[0] for row in visible_query.with_entities(Customer.owner_id)
        .filter(Customer.owner_id.isnot(None)).distinct().all()
    ]
    filter_owners = (
        User.query.filter(User.id.in_(visible_owner_ids))
        .order_by(User.real_name, User.id).all()
        if visible_owner_ids else []
    )
    # 产品大类下拉：只列当前可见客户中实际出现的取值（不暴露范围外数据）。
    product_categories = [
        row[0] for row in visible_query.with_entities(Customer.product_category)
        .filter(Customer.product_category.isnot(None),
                Customer.product_category != "").distinct().order_by(
            Customer.product_category).all()
    ]
    query = _apply_customer_scope(visible_query, scope)
    # 与导出共用同一筛选口径（q/type/stage/dept_id/region_code，AND）。
    query = _apply_customer_filters(query, request.args)

    # 范围页签：数量按“当前其它筛选”计算；点击只改 scope。
    scope_values = ["my", "coowner"]
    if role in (MANAGER, GM, SUPER):
        scope_values.append("dept")
    if role in (GM, SUPER):
        scope_values.append("all")
    scope_tabs = []
    for value in scope_values:
        count_query = _apply_customer_filters(
            _apply_customer_scope(visible_query, value), request.args)
        scope_tabs.append({
            "value": value,
            "label": SCOPE_LABELS[value],
            "count": count_query.count(),
            "active": scope == value,
            "url": _list_url({**filters, "scope": value}),
        })

    # 阶段快捷条：当前范围 + 当前其它筛选，排除 stage 本身。
    stage_args = dict(request.args)
    stage_args.pop("stage", None)
    stage_base = _apply_customer_filters(
        _apply_customer_scope(visible_query, scope), stage_args, include_stage=False)
    stage_count_map = {
        stage: count for stage, count in (
            stage_base.with_entities(Customer.stage, func.count(Customer.id))
            .group_by(Customer.stage).all()
        )
    }
    stage_tabs = [{
        "value": "",
        "label": "全部阶段",
        "count": stage_base.count(),
        "active": filters["stage"] == "",
        "url": _list_url({**filters, "stage": ""}),
    }]
    for stage in svc.CUSTOMER_STAGES:
        stage_tabs.append({
            "value": stage,
            "label": stage,
            "count": int(stage_count_map.get(stage, 0)),
            "active": filters["stage"] == stage,
            "url": _list_url({**filters, "stage": stage}),
        })

    # 分页下推到 SQL：原来把全部客户读进内存再切片，客户上千后每页都要全表
    total = query.count()
    per_page = 20
    pages = max(1, (total + per_page - 1) // per_page)
    page_num = min(max(1, request.args.get("page", 1, type=int) or 1), pages)
    customers = (
        query.order_by(Customer.created_at.desc())
        .offset((page_num - 1) * per_page).limit(per_page).all()
    )
    base_args = {k: v for k, v in filters.items() if v not in (None, "")}
    from models import CustomerCoOwner, PartyLink
    ids = [c.id for c in customers]
    # F1-2/F1-5：最新进展 + 完整协办人各一条批量查询（禁止逐行查库）。
    latest_followups = _latest_followup_map(ids)
    coowner_names = _coowner_names_map(ids)
    linked_supplier_ids = {
        link.customer_id for link in PartyLink.query.filter(
            PartyLink.customer_id.in_(ids)).all()
    } if ids else set()
    # A6：停滞天数一次批量取（services 层复用 health 的算法，避免逐行查库）
    stale_days = svc.stale_days_map(customers)
    # 协办标识：只标注"当前用户是协办"的客户，一次查询取本页
    coowner_ids = {
        row.customer_id for row in CustomerCoOwner.query.filter(
            CustomerCoOwner.user_id == current_user.id,
            CustomerCoOwner.status == "active",
            CustomerCoOwner.customer_id.in_(ids)).all()
    } if ids else set()
    from services import custom_field_service
    cf_cols = custom_field_service.list_fields()
    cf_map = custom_field_service.values_map("customer", ids) if cf_cols else {}
    saved_views = _saved_views_for_current_user()
    return render_template(
        "customer_list.html",
        customers=customers,
        types=CUSTOMER_TYPES,
        stages=svc.CUSTOMER_STAGES,
        filter_depts=filter_depts,
        filter_owners=filter_owners,
        product_categories=product_categories,
        total=total,
        page_num=page_num,
        pages=pages,
        base_args=base_args,
        filters=filters,
        has_filter=any(filters.get(key) for key in (
            "q", "type", "stage", "dept_id", "region", "region_code",
            "owner_id", "updated_after", "stale_min", "product_category",
        )) or scope != _default_customer_scope(role),
        scope=scope,
        scope_tabs=scope_tabs,
        stage_tabs=stage_tabs,
        saved_views=saved_views,
        saved_view_limit=SAVED_VIEW_LIMIT,
        saved_view_filter_keys=SAVED_VIEW_FILTER_KEYS,
        linked_supplier_ids=linked_supplier_ids,
        coowner_ids=coowner_ids,
        coowner_names=coowner_names,
        latest_followups=latest_followups,
        stale_days=stale_days,
        cf_cols=cf_cols,
        cf_map=cf_map,
        crm_on=crm_mode(),
        crm_role=role_of(current_user),
        # D44：导出入口按**导出授权**显隐（服务端仍在路由里独立强制，前端只是配合）
        can_export=can_export_customers(authz_context()),
        transfer_users=repo.active_users() if crm_mode() and role_of(current_user) in ("manager", "gm", "super") else [],
    )


@bp.route("/customers/new", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def new_customer():
    if request.method == "GET":
        return render_form()
    data = form_data()
    try:
        customer, n_files, file_errors = svc.create_customer(data, current_user, _save_files_for)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return render_form(data=e.data or data)
    except custom_field_service.FieldError as e:
        # 自定义字段校验失败：值已在 request.form 里，重新渲染即可回填
        flash(e.message, "error")
        return render_form(data=data)
    flash("客户建档成功" + (f"，已上传 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("customers.customer_detail", cid=customer.id))


@bp.route("/customers/maintenance")
@login_required
@module_permission("customer", "view")
def list_maintenance():
    """客户维护（2026-12-16 导航重组·业务管理视图）。

    与资料管理→客户管理（list_customers，含建档/批量导入/导出）共用同一
    列表逻辑与数据范围；模板按请求路径判定 ``g.manage_view``：本路径隐藏
    新建/批量导入/导出入口，只保留日常维护、跟进、归属、移交等业务操作。
    """
    return list_customers()


@bp.route("/customers/<int:cid>")
@login_required
@module_permission("customer", "view")
def customer_detail(cid):
    customer = customer_visible_or_404(cid)
    # V1.3 §5.1：公共池客户在认领形成归属前不提供完整档案（防止客户资源被无偿获取），
    # 引导回公共客户池列表 —— 那里是脱敏视图（名称/地区/原阶段/释放原因/释放时间）。
    if not can_view_full_archive(customer, build_permission_context(current_user)):
        flash(PUBLIC_DETAIL_DENIED_MESSAGE, "error")
        if crm_mode():
            return redirect(url_for("crm.public_pool"))
        abort(403)
    return render_detail(customer)


@bp.route("/customers/<int:cid>/transfer-request", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def transfer_request(cid):
    """主负责人发起部门内移交申请；审批前不改客户归属。"""
    from models import User

    customer = customer_visible_or_404(cid)
    if not can_view_full_archive(customer, build_permission_context(current_user)):
        abort(403)
    to_user_id = request.form.get("to_user_id", type=int)
    target = db.session.get(User, to_user_id) if to_user_id else None
    try:
        transfer_request_svc.apply(
            customer,
            target,
            (request.form.get("reason") or "").strip(),
            (request.form.get("note") or "").strip(),
            current_user,
        )
    except transfer_request_svc.TransferRequestError as exc:
        if exc.permission:
            abort(403)
        flash(str(exc), "error")
    else:
        flash("移交申请已提交，等待部门经理审批；审批前客户归属不变", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/delete", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def delete_customer(cid):
    """客户逻辑删除：先强制授权，再二次确认，最后调用独立删除服务。"""
    customer = customer_visible_or_404(cid)
    if not can_delete_customer(build_permission_context(current_user)):
        abort(403, description="客户删除仅限管理员")

    reason = (request.form.get("reason") or "").strip()
    if request.form.get("confirm") != "1":
        flash("客户删除需要二次确认，本次未执行任何变更", "error")
        return render_detail(customer, delete_reason=reason)

    try:
        delete_svc.soft_delete_customer(customer, current_user, reason)
    except delete_svc.CustomerDeleteError as exc:
        flash(str(exc), "error")
        return render_detail(customer, delete_reason=reason)

    db.session.commit()
    flash(f"客户 {customer.customer_no} 已逻辑删除，历史记录已保留", "success")
    return redirect(url_for("customers.list_customers"))


def render_detail(customer, **extra):
    """客户详情页渲染（R5-4 升级确认面板等复用同一套上下文）。

    ``extra`` 优先级高于默认上下文（例如 ``upgrade_prompt``）。
    """
    from models import (Attachment, CustomerClaim, CustomerReleaseRequest,
                        CustomerTransferRequest)
    from domain import customer_pool as pool_rules, masterdata
    from services import customer_stage_service as stage_svc
    from services import customer_health_service as health_svc
    from services import customer_health_history_service as health_history_svc
    from services import party_service
    from services import custom_field_service
    if not can_view_full_archive(customer, build_permission_context(current_user)):
        # 复用入口的同一道 §5.1 禁令，避免任何渲染路径绕过脱敏
        flash(PUBLIC_DETAIL_DENIED_MESSAGE, "error")
        if crm_mode():
            return redirect(url_for("crm.public_pool"))
        abort(403)
    active = rules.active_followups(customer.followups)
    followups = rules.sort_followups(active)
    # 跟进附件按跟进记录分组（一次查询，避免逐条查库）
    followup_atts = {}
    if followups:
        rows = Attachment.query.filter(
            Attachment.biz_type == "followup",
            Attachment.biz_id.in_([f.id for f in followups]),
            Attachment.status == "active",
        ).order_by(Attachment.created_at.desc()).all()
        for att in rows:
            followup_atts.setdefault(att.biz_id, []).append(att)
    ctx = authz_context()
    # P2-13：记跟进弹窗内的样品快捷入口数据（只取当前范围内未关联记录）。
    sample_quick = {"enabled": False, "rows": [], "can_link": False}
    from config import module_enabled as _module_enabled
    from services import sample_service as _sample_svc
    if _module_enabled("sample"):
        sample_quick["enabled"] = True
        sample_quick["can_link"] = _sample_svc.can_link_customer(customer, ctx)
        sample_quick["rows"] = _sample_svc.ledger_query(
            ctx, {"link_status": "未关联"}).limit(10).all()
    followup_plans = followup_plan_svc.plans_for_customer(customer)
    plan_manageable_ids = {
        plan.id for plan in followup_plans
        if followup_plan_svc.can_manage_plan(
            plan, current_user, ctx=ctx
        )
    }
    active_coowners = [
        row for row in customer.co_owners if row.status == "active"
    ]
    actor_is_coowner = bool(
        ctx.user_id is not None
        and coowner_edit.is_active_coowner(customer, ctx.user_id)
    )
    health_value, health_level = health_svc.health_score(customer)
    health_trend = health_history_svc.trend_for(customer, days=30)
    last_followup_date = health_svc.last_followup_date(customer)
    stale_days = health_svc.days_since_followup(customer)
    if stale_days is None and customer.created_at:
        stale_days = max(0, (date.today() - customer.created_at.date()).days)

    open_items = []
    for row in CustomerClaim.query.filter_by(
            customer_id=customer.id, status="pending").all():
        open_items.append({
            "kind": "approval",
            "title": "认领申请待审批",
            "detail": f"{row.claimant_name or '员工'}提交，等待部门经理处理",
        })
    for row in CustomerReleaseRequest.query.filter_by(
            customer_id=customer.id, status="pending").all():
        open_items.append({
            "kind": "approval",
            "title": "释放申请待审批",
            "detail": "审批完成前客户归属不变",
        })
    pending_transfer_request = (
        CustomerTransferRequest.query
        .filter_by(customer_id=customer.id, status="pending")
        .order_by(CustomerTransferRequest.created_at.desc(),
                  CustomerTransferRequest.id.desc())
        .first()
    )
    if pending_transfer_request is not None:
        receiver_name = (
            pending_transfer_request.to_user.real_name
            if pending_transfer_request.to_user
            else f"员工 #{pending_transfer_request.to_user_id}"
        )
        applicant_name = (
            pending_transfer_request.applicant.real_name
            if pending_transfer_request.applicant
            else f"员工 #{pending_transfer_request.applicant_id}"
        )
        open_items.append({
            "kind": "approval",
            "title": "移交申请待审批",
            "detail": (
                f"{applicant_name} 申请移交给 {receiver_name}；"
                "审批完成前客户归属不变"
            ),
        })

    overdue_due = None
    if followups:
        latest_followup = followups[0]
        due = latest_followup.next_at or latest_followup.next_date
        if due is not None:
            overdue_due = due.date() if hasattr(due, "date") else due
            if overdue_due < date.today():
                open_items.append({
                    "kind": "overdue",
                    "title": "跟进已逾期",
                    "detail": f"计划跟进日期 {overdue_due.isoformat()}",
                })
    if not overdue_due and stale_days is not None and health_svc.is_stale(customer):
        open_items.append({
            "kind": "overdue",
            "title": "客户维护已停滞",
            "detail": f"距最近跟进 {stale_days} 天，请尽快补充维护记录",
        })
    if masterdata.missing_labels(masterdata.PARTY_CUSTOMER, customer):
        missing = masterdata.missing_labels(masterdata.PARTY_CUSTOMER, customer)
        open_items.append({
            "kind": "missing",
            "title": "客户资料待补全",
            "detail": "缺少：" + "、".join(missing),
        })

    stages = list(svc.CUSTOMER_STAGES)
    current_stage = customer.stage or "线索"
    try:
        stage_position = stages.index(current_stage)
    except ValueError:
        stage_position = 0

    last_followup_label = "—"
    if customer.last_followup_at:
        last_followup_label = customer.last_followup_at.strftime("%Y-%m-%d %H:%M")
    elif last_followup_date:
        last_followup_label = last_followup_date.strftime("%Y-%m-%d")

    can_edit_scope = _scope_allowed(customer, can_edit_customer)
    can_coowner_edit_scope = (not can_edit_scope) and coowner_can_edit(customer)
    can_transfer_scope = (
        customer.pool_status == pool_rules.PRIVATE
        and not actor_is_coowner
        and _scope_allowed(customer, can_transfer)
    )
    can_apply_transfer_request = (
        pending_transfer_request is None
        and transfer_request_svc.can_apply(customer, current_user)
    )
    transfer_request_candidates = []
    if can_apply_transfer_request:
        transfer_request_candidates = [
            user for user in repo.active_users()
            if user.dept_id == customer.dept_id
            and user.id != customer.owner_id
        ]
    context = dict(
        customer=customer,
        contacts=customer.contacts,
        active_coowners=active_coowners,
        followups=followups,
        followup_plans=followup_plans,
        plan_manageable_ids=plan_manageable_ids,
        followup_map={f.id: f for f in followups},
        followup_atts=followup_atts,
        editable_followup_ids=svc.followup_editable_ids(
            customer, current_user, followups, action="delete", ctx=ctx),
        correctable_followup_ids=svc.followup_editable_ids(
            customer, current_user, followups, action="correct", ctx=ctx),
        # 写操作入口按范围级授权显隐（服务端仍会独立强制校验，前端只是配合）
        can_edit_scope=can_edit_scope,
        # A3：协办人编辑入口 —— 只在「非主负责/GM/经理、但是有效协办人」时点亮，
        # 进入的是字段级白名单编辑态（服务端强制，前端只配合显隐）。
        can_coowner_edit=can_coowner_edit_scope,
        can_followup_scope=_scope_allowed(customer, can_write_followup),
        can_attach_scope=can_attach_scope(customer),
        can_delete=can_delete_customer(ctx),
        can_export_scope=can_export_customer(customer, ctx),
        can_transfer_scope=can_transfer_scope,
        can_apply_transfer_request=can_apply_transfer_request,
        can_withdraw_transfer_request=(
            pending_transfer_request is not None
            and pending_transfer_request.applicant_id == ctx.user_id
        ),
        pending_transfer_request=pending_transfer_request,
        transfer_request_candidates=transfer_request_candidates,
        transfer_reason_items=pool_rules.transfer_reason_items(),
        direct_release_allowed=can_direct_release(customer, ctx),
        apply_release_allowed=can_apply_release(customer, ctx),
        attachments=attachments_for("customer", customer.id),
        users=repo.active_users(),
        missing=masterdata.missing_labels(masterdata.PARTY_CUSTOMER, customer),
        linked_supplier=party_service.supplier_of(customer),
        cf_rows=custom_field_service.display_rows("customer", customer.id),
        cf_all_fields=custom_field_service.definitions("customer"),
        sample_quick=sample_quick,
        # §13 关联卡片（F7-3/F7-4、A-13.1~A-13.3）：每次请求按当前归属实时重算
        relation_rows=relation_svc.card_rows(customer, ctx),
        relation_max=relation_svc.max_active_relations(),
        relation_entry=relation_entry_allowed(customer),
        # 阶段变更（R1-5/R1-6/R1-13）：阶段流水与入口显隐（服务端仍然强制）
        stage_history=stage_svc.history_rows(customer),
        can_stage_scope=stage_svc.can_change_stage(customer, ctx=ctx, actor=current_user),
        stages=stages,
        stage_position=stage_position,
        invalid_reason_options=stage_svc.invalid_reason_options(),
        timeline=timeline_svc.timeline_for(customer, limit=100),
        health_score=health_value,
        health_level=health_level,
        health_trend=health_trend,
        last_followup_label=last_followup_label,
        stale_days=stale_days,
        open_items=open_items,
        pool_status_label=pool_rules.POOL_STATUS_LABELS.get(
            customer.pool_status, customer.pool_status or "—"
        ),
        today=date.today().isoformat(),
        upgrade_prompt=None,
    )
    context.update(extra)
    return render_template("customer_detail.html", **context)


def _save_coowner_edits(customer, data, cid):
    """A3：协办人编辑提交的字段级白名单通道。

    * ``filter_coowner_update`` 把提交体拆成 ``(allowed, rejected)``：
      * ``rejected`` 非空 → **整次拒绝**，flash 明确提示 + 403 回显表单，**零写库**
        （不得静默丢弃或部分保存）；
      * ``allowed`` 非空 → 只把白名单字段交给 ``update_customer``（附当前名称以过
        「名称必填」入口校验；值相同不会判为变更）；
      * 两者皆空 → 无改动，直接回详情页。
    权限侧已在 ``edit_customer`` 判定 ``coowner_mode``；本函数只做白名单收口。
    """
    allowed, rejected = coowner_edit.filter_coowner_update(customer, data)
    if rejected:
        flash(coowner_edit.rejected_message(rejected), "error")
        # 403 + 回显：用户既看到明确提示，也看得到表单（不写库）。
        return render_form(customer=customer, data=data), 403
    if not allowed:
        flash("未检测到可修改的业务字段变更，本次未保存", "info")
        return redirect(url_for("customers.customer_detail", cid=cid))
    # 只提交白名单字段；名称随行只为满足「名称必填」入口校验（同值不判变更）。
    payload = {"name": customer.name}
    payload.update(allowed)
    try:
        customer, n_files, file_errors = svc.update_customer(
            customer, payload, current_user, None)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return render_form(customer=customer, data=data)
    except custom_field_service.FieldError as e:
        flash(e.message, "error")
        return render_form(customer=customer, data=data)
    flash("已保存" + (f"，新增 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/edit", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def edit_customer(cid):
    from models import Customer
    customer = customer_visible_or_404(cid)
    # V1.3 §5.1：公共池客户在认领形成归属前不提供完整档案。编辑表单会渲染
    # 税号/地址/备注等完整字段，因此与详情/移交/阶段/导出同一道闸门。
    # 此前只有本路由漏了这道闸：非超管靠 can_edit_customer 的「公共池一律
    # 不可编辑」被挡，但超管在 _scope_allowed 里直通（D42 未收口），于是
    # 仍能打开/提交公共池客户的完整表单（D63 的残余路径，D66 补强时收口）。
    if not can_view_full_archive(customer, build_permission_context(current_user)):
        flash(PUBLIC_DETAIL_DENIED_MESSAGE, "error")
        if crm_mode():
            return redirect(url_for("crm.public_pool"))
        abort(403)
    # D41 核心修复：范围级编辑授权（协办人 / 跨部门经理一律 403），
    # 必须在读取表单与任何落库之前判定。
    # A3（2026-12-09 客户裁定）：有效协办人放行进入本路由，但走**字段级白名单**通道。
    owner_edit = _scope_allowed(customer, can_edit_customer)
    coowner_mode = (not owner_edit) and coowner_can_edit(customer)
    if not owner_edit and not coowner_mode:
        require_edit_scope(customer)  # 非主负责/经理/GM/超管 且 非有效协办 → 403
    if request.method == "GET":
        return render_form(customer=customer)
    data = form_data()
    if coowner_mode:
        return _save_coowner_edits(customer, data, cid)
    try:
        customer, n_files, file_errors = svc.update_customer(customer, data, current_user, _save_files_for)
    except svc.ConfirmRequired as e:
        # A4：名称/税号/归属变更未确认 → 本次不落库，回填表单并要求二次确认
        flash(e.message, "error")
        return render_form(customer=customer, data=e.data or data, confirm_key_change=True)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return render_form(customer=customer, data=e.data or data)
    except custom_field_service.FieldError as e:
        flash(e.message, "error")
        return render_form(customer=customer, data=data)
    flash("已保存" + (f"，新增 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("customers.customer_detail", cid=cid))


def _merge_candidate_data(primary, query_text):
    """合并预览候选与影响计数；查询只服务于管理员预览，不承载合并规则。"""
    from sqlalchemy import func, or_

    from models import Customer, CustomerFollowup, CustomerRelation

    query = Customer.query.filter(
        Customer.id != primary.id,
        Customer.is_deleted.is_(False),
    )
    query_text = (query_text or "").strip()
    if query_text:
        like = f"%{query_text}%"
        query = query.filter(or_(
            Customer.name.ilike(like),
            Customer.customer_no.ilike(like),
        ))
    candidates = (
        query.order_by(Customer.updated_at.desc().nullslast(), Customer.id.desc())
        .limit(50)
        .all()
    )
    ids = [row.id for row in candidates]
    if not ids:
        return query_text, candidates

    followup_counts = dict(
        db.session.query(CustomerFollowup.customer_id, func.count(CustomerFollowup.id))
        .filter(CustomerFollowup.customer_id.in_(ids))
        .group_by(CustomerFollowup.customer_id)
        .all()
    )
    relation_counts = {cid: 0 for cid in ids}
    relations = (
        db.session.query(CustomerRelation.customer_a_id, CustomerRelation.customer_b_id)
        .filter(
            CustomerRelation.status == "active",
            or_(
                CustomerRelation.customer_a_id.in_(ids),
                CustomerRelation.customer_b_id.in_(ids),
            ),
        )
        .all()
    )
    for customer_a_id, customer_b_id in relations:
        if customer_a_id in relation_counts:
            relation_counts[customer_a_id] += 1
        if customer_b_id in relation_counts:
            relation_counts[customer_b_id] += 1

    for candidate in candidates:
        candidate.preview_followup_count = followup_counts.get(candidate.id, 0)
        candidate.preview_relation_count = relation_counts.get(candidate.id, 0)
    return query_text, candidates


def _render_merge_customer(primary, *, query_text="", selected_id=None,
                           reason="", form_error=""):
    """渲染合并预览页；GET/POST 都复用同一份候选与主记录上下文。"""
    query_text, candidates = _merge_candidate_data(primary, query_text)
    return render_template(
        "customer_merge.html",
        primary=primary,
        candidates=candidates,
        query_text=query_text,
        selected_id=selected_id,
        merge_reason=reason,
        form_error=form_error,
    )


@bp.route("/customers/<int:cid>/merge", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def merge_customer(cid):
    """R4-4：客户合并。**仅系统管理员**可执行（服务端强制，非前端隐藏按钮）。

    保留主记录（cid），从记录的进展/阶段流水/协办关系并入主记录并标注来源，
    从记录逻辑删除。非管理员一律 403，连进入服务层的资格都没有。
    """
    if not is_super_admin():
        abort(403, description="客户合并仅系统管理员可执行（V1.3 R4-4）")
    primary = customer_visible_or_404(cid)
    if request.method == "GET":
        return _render_merge_customer(
            primary,
            query_text=request.args.get("q", ""),
        )

    secondary_id = request.form.get("secondary_id", type=int)
    reason = (request.form.get("reason") or "").strip()
    query_text = request.form.get("q", "")
    if not secondary_id:
        return _render_merge_customer(
            primary,
            query_text=query_text,
            reason=reason,
            form_error="请选择要并入的客户",
        ), 400
    secondary = customer_visible_or_404(secondary_id)
    if not reason:
        return _render_merge_customer(
            primary,
            query_text=query_text,
            selected_id=secondary_id,
            form_error="请填写合并原因",
        ), 400
    if len(reason) > 500:
        return _render_merge_customer(
            primary,
            query_text=query_text,
            selected_id=secondary_id,
            reason=reason,
            form_error="合并原因不能超过 500 字",
        ), 400
    confirmed_by_no = (
        request.form.get("confirm_secondary_no") or ""
    ).strip() == secondary.customer_no
    confirmed_by_checkbox = request.form.get("confirm") == "1"
    if not confirmed_by_no and not confirmed_by_checkbox:
        return _render_merge_customer(
            primary,
            query_text=query_text,
            selected_id=secondary_id,
            reason=reason,
            form_error="请勾选不可撤销确认，或输入次客户编号完成二次确认",
        ), 400
    from utils.audit import write_log

    write_log(
        "客户合并确认",
        "客户",
        primary.customer_no,
        f"保留 {primary.customer_no}（{primary.name}），"
        f"并入 {secondary.customer_no}（{secondary.name}）；原因：{reason}",
    )
    try:
        svc.merge_customers(primary, secondary, current_user)
    except svc.ValidationError as e:
        db.session.rollback()
        return _render_merge_customer(
            primary,
            query_text=query_text,
            selected_id=secondary_id,
            reason=reason,
            form_error=e.message,
        ), 400
    flash(f"已把 {secondary.customer_no} 并入 {primary.customer_no}"
          "（进展/阶段流水/协办关系已迁移并标注来源，从记录已逻辑删除；"
          f"合并原因：{reason}）", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/contacts", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def add_contact(cid):
    from models import Customer
    customer = customer_visible_or_404(cid)
    require_edit_scope(customer)   # 联系人属客户档案从属数据：协办人不得改
    try:
        svc.add_contact(customer, request.form, current_user)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    flash("联系人已添加", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/contacts/<int:contact_id>/delete", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def delete_contact(cid, contact_id):
    from models import Customer
    customer = customer_visible_or_404(cid)
    require_edit_scope(customer)   # 删除联系人同样属编辑客户档案
    svc.delete_contact(customer, contact_id)
    return redirect(url_for("customers.customer_detail", cid=cid))


def _short_label_from_form():
    """P2-12：附件简称/说明；空值兼容，长度与 Attachment.short_label 对齐。"""
    return (request.form.get("short_label") or "").strip()[:64]


def _save_followup_with_attachments(customer, form, actor):
    """P2-11：跟进记录与随单附件**同一事务**落库，任一失败整单回滚。

    ``customer_service.add_followup`` 自带 commit，无法把附件纳入同一事务；
    这里复用同一套校验 / R5-4 升级判定 / 写日志口径，只把落库动作收在单次
    commit 内，避免「跟进成功但附件丢」或「附件成功但跟进丢」。
    """
    from datetime import date as _date
    from models import CustomerFollowup
    from utils.audit import write_log
    from utils.dateutil_cn import parse_cn_date
    from utils.people import user_name

    way, content, next_at = svc._clean_followup_input(form)
    choice = svc._followup_choice(form)
    signal = svc._upgrade_signal(customer, content, actor)
    if signal and choice not in (svc.UPGRADE_YES, svc.UPGRADE_NO):
        raise svc.FollowupUpgradePrompt(
            "该进展属于「已洽谈/已报价/已打样」类，是否将客户升级为意向阶段？"
            "（V1.3 R5-4，由填写人确认）",
            {
                "way": way, "content": content,
                "next_at": next_at.strftime("%Y-%m-%d %H:%M"),
                "follow_date": (form.get("follow_date") or "").strip(),
            },
        )

    follow_date = parse_cn_date(form.get("follow_date")) or _date.today()
    follow = CustomerFollowup(
        customer_id=customer.id,
        follow_date=follow_date,
        way=way,
        content=content,
        next_at=next_at,
        next_date=next_at.date(),      # 旧字段双写（AGENTS §6.4）
        user_id=getattr(actor, "id", None),
        owner_id=getattr(actor, "id", None),
        owner_name=user_name(getattr(actor, "id", None), ""),
        status=rules.FOLLOWUP_ACTIVE,
    )
    db.session.add(follow)
    db.session.flush()   # 先拿到 follow.id，附件才能以 biz_id 挂上来

    if signal and choice == svc.UPGRADE_YES:
        from services import customer_stage_service as stage_svc
        stage_svc.change_stage(
            customer, rules.STAGE_INTENT, actor,
            reason="填写「已洽谈/已报价/已打样」类进展，填写人确认升级为意向阶段"
                   "（V1.3 R5-4）",
            commit=False,
        )

    short_label = _short_label_from_form()
    attached = []
    dept_name = customer.dept.name if customer.dept else None
    for upload in request.files.getlist("followup_files"):
        if not upload or not upload.filename:
            continue
        att = save_attachment(upload, "followup", follow.id,
                              getattr(actor, "id", None), dept_name)
        if att is None:
            continue
        att.short_label = short_label
        attached.append(att)

    svc.refresh_last_followup_times(customer)
    write_log(
        "新增跟进", "客户", customer.id,
        f"跟进日期 {follow_date}；下次跟进 {next_at.date()}"
        + (f"；随单附件 {len(attached)} 个" if attached else ""),
    )
    # 单次 commit：跟进记录 + 阶段升级 + 附件 + 日志同生共死。
    db.session.commit()
    return follow, len(attached)


@bp.route("/customers/<int:cid>/followups", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def add_followup(cid):
    from models import Customer
    customer = customer_visible_or_404(cid)
    require_followup_scope(customer)   # R5-2：协办人可填写进展
    try:
        follow, n_files = _save_followup_with_attachments(
            customer, request.form, current_user)
    except svc.FollowupUpgradePrompt as e:
        # R5-4：命中升级信号 → 本次**不落库**，回显确认面板；
        # 填写人确认后带着 upgrade_choice=yes/no 重新提交（提示与确认都走表单参数）。
        flash(e.message, "info")
        return render_detail(customer, upgrade_prompt=e.data, upgrade_message=e.message)
    except svc.ValidationError as e:
        db.session.rollback()
        flash(e.message, "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    except ValueError as e:
        # 随单附件类型/大小不合规：整单回滚，跟进记录也不落库（P2-11）。
        db.session.rollback()
        flash(str(e), "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    flash("跟进记录已保存" + (f"，已上传 {n_files} 个附件" if n_files else ""), "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/samples/<int:sid>/link-from-followup", methods=["POST"])
@login_required
@module_permission("customer", "edit")
@module_permission("sample", "edit")
def link_sample_from_followup(cid, sid):
    """P2-13：从记跟进弹窗把一条未关联样品记录挂到当前客户。

    权限走 sample_service 的关联判定（主负责/经理/GM/超管，协办人不可），
    样品范围走台账同一查询，越权或已关联一律不落库。关联结果与样品台账同源。
    """
    from config import module_enabled
    from domain import sample as sample_rules
    from models import SampleMail
    from services import sample_service as sample_svc
    from utils.audit import write_log

    if not module_enabled("sample"):
        abort(404)
    customer = customer_visible_or_404(cid)
    ctx = authz_context()
    if not sample_svc.can_link_customer(customer, ctx):
        abort(403, description="无权把样品记录关联到该客户")
    sample = sample_svc.ledger_query(ctx).filter(
        SampleMail.id == sid,
        SampleMail.customer_id.is_(None),
        SampleMail.link_status == sample_rules.LINK_UNMATCHED,
    ).first()
    if sample is None:
        flash("样品记录不存在、已关联或不在可见范围内", "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    if hasattr(sample_svc, "link_sample"):
        sample_svc.link_sample(sample, customer)   # 服务内写日志 + commit
    else:
        # P2-02 服务尚未提供关联函数时的兜底：仍按同口径更新并记录操作人/依据。
        sample.customer_id = customer.id
        sample.customer_name = customer.name or ""
        sample.link_status = sample_rules.LINK_MATCHED
        write_log(
            "人工关联", "样品快递", sample.process_instance_id,
            f"记跟进弹窗关联客户：{customer.name}(#{customer.id})；"
            f"操作人 {current_user.id}；审批单号 {sample.process_instance_id}",
        )
        db.session.commit()
    flash(f"已将样品记录关联到「{customer.name}」（与样品台账一致）", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


def _followup_plan_or_404(cid, pid):
    from models import CustomerFollowupPlan

    plan = db.session.get(CustomerFollowupPlan, pid)
    if plan is None or plan.customer_id != cid:
        abort(404)
    return plan


@bp.route("/customers/<int:cid>/plans", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def create_followup_plan(cid):
    """Create a planned follow-up from customer 360."""
    from models import User

    customer = customer_visible_or_404(cid)
    owner_id = request.form.get("owner_id", type=int) or current_user.id
    owner = db.session.get(User, owner_id)
    try:
        plan = followup_plan_svc.create_plan(
            customer,
            request.form.get("plan_date"),
            request.form.get("way"),
            request.form.get("note"),
            owner,
            current_user,
        )
    except followup_plan_svc.FollowupPlanPermissionError as exc:
        abort(403, description=str(exc))
    except followup_plan_svc.FollowupPlanError as exc:
        flash(str(exc), "error")
    else:
        flash(f"跟进计划已创建：{plan.plan_date}", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route(
    "/customers/<int:cid>/plans/<int:pid>/complete", methods=["POST"]
)
@login_required
@module_permission("customer", "edit")
def complete_followup_plan(cid, pid):
    """Complete a plan and append its result to the customer timeline."""
    customer_visible_or_404(cid)
    plan = _followup_plan_or_404(cid, pid)
    try:
        result = followup_plan_svc.complete_plan(
            plan,
            request.form.get("result"),
            request.form.get("next_action"),
            request.form.get("next_date"),
            current_user,
        )
    except followup_plan_svc.FollowupPlanPermissionError as exc:
        abort(403, description=str(exc))
    except followup_plan_svc.FollowupPlanError as exc:
        flash(str(exc), "error")
    else:
        message = "跟进计划已完成，结果已写入跟进记录"
        if result["next_plan"] is not None:
            message += (
                f"；已自动生成下次计划 {result['next_plan'].plan_date}"
            )
        flash(message, "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route(
    "/customers/<int:cid>/plans/<int:pid>/reschedule", methods=["POST"]
)
@login_required
@module_permission("customer", "edit")
def reschedule_followup_plan(cid, pid):
    """Move a planned follow-up to a new date."""
    customer_visible_or_404(cid)
    plan = _followup_plan_or_404(cid, pid)
    try:
        followup_plan_svc.reschedule_plan(
            plan, request.form.get("plan_date"), current_user
        )
    except followup_plan_svc.FollowupPlanPermissionError as exc:
        abort(403, description=str(exc))
    except followup_plan_svc.FollowupPlanError as exc:
        flash(str(exc), "error")
    else:
        flash("跟进计划已改期", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route(
    "/customers/<int:cid>/plans/<int:pid>/cancel", methods=["POST"]
)
@login_required
@module_permission("customer", "edit")
def cancel_followup_plan(cid, pid):
    """Cancel a planned follow-up without writing a completion record."""
    customer_visible_or_404(cid)
    plan = _followup_plan_or_404(cid, pid)
    try:
        followup_plan_svc.cancel_plan(
            plan, current_user, request.form.get("reason") or ""
        )
    except followup_plan_svc.FollowupPlanPermissionError as exc:
        abort(403, description=str(exc))
    except followup_plan_svc.FollowupPlanError as exc:
        flash(str(exc), "error")
    else:
        flash("跟进计划已取消", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups/<int:fid>/correct", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def correct_followup(cid, fid):
    """R5-5：更正进展（追加更正版本，保留原内容与更正原因，不物理删除）。"""
    from models import Customer
    customer = customer_visible_or_404(cid)
    require_followup_scope(customer)
    try:
        svc.correct_followup(customer, fid, request.form, current_user)
        flash("已保存更正：原内容与更正原因都保留，时间轴可查", "success")
    except svc.ValidationError as e:
        flash(e.message, "error")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/stage", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def change_stage(cid):
    """阶段变更入口（R1-5/R1-6/R1-13/§4.5）。

    权限与全部必填/确认规则都在 ``customer_stage_service.change_stage`` 内服务端
    强制；本路由只做 §5.1 公共池禁令、403 转换与响应组装（AGENTS §2.2）。
    """
    from services import customer_stage_service as stage_svc
    customer = customer_visible_or_404(cid)
    if not can_view_full_archive(customer, build_permission_context(current_user)):
        abort(403, description=PUBLIC_DETAIL_DENIED_MESSAGE)
    try:
        history = stage_svc.change_stage(
            customer, request.form.get("stage"), current_user,
            reason=request.form.get("reason") or "",
            deal_date=request.form.get("deal_date"),
            basis=request.form.get("basis") or "",
            manager_confirmed=request.form.get("manager_confirmed") == "1",
            release_reason=request.form.get("release_reason") or "",
        )
    except stage_svc.StagePermissionError as e:
        abort(403, description=str(e) or AUTHZ_DENIED)
    except stage_svc.StageError as e:
        flash(str(e), "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    if history is None:
        flash("阶段未变化，未写阶段流水", "info")
    else:
        flash(f"阶段已变更（{history.from_stage} → {history.to_stage}），已写阶段流水",
              "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups/<int:fid>/delete", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def delete_followup(cid, fid):
    from models import Customer
    customer = customer_visible_or_404(cid)
    # 入口用写进展授权（协办人可到达），细粒度「本人 / 客户责任人 /
    # 本部门经理」由 svc.delete_followup 的既有规则二次判定。
    require_followup_scope(customer)
    try:
        svc.delete_followup(customer, fid, current_user)
        flash("该条跟进已作废（保留痕迹，可查操作日志）", "success")
    except svc.ValidationError as e:
        flash(e.message, "error")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups/<int:fid>/attachment", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def upload_followup_attachment(cid, fid):
    """给单条跟进记录挂附件（合同、报价单、沟通截图等）。"""
    from models import Customer
    from extensions import db
    from utils.audit import write_log
    customer = customer_visible_or_404(cid)
    if not can_attach_scope(customer):
        abort(403, description=AUTHZ_DENIED)
    follow = next((f for f in customer.followups if f.id == fid), None)
    if follow is None:
        flash("跟进记录不存在", "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    try:
        att = save_attachment(request.files.get("file"), "followup", fid, current_user.id)
        if not att:
            flash("未选择文件", "error")
        else:
            # P2-12：简称/说明与附件同事务写入，空值保持 NULL（历史附件照常显示原文件名）。
            short_label = _short_label_from_form()
            if short_label:
                att.short_label = short_label
            write_log("上传附件", "客户跟进", fid,
                      short_label or att.original_name)
            db.session.commit()
            flash("跟进附件已上传", "success")
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "error")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups/export")
@login_required
@module_permission("customer", "view")
def export_followups(cid):
    """导出该客户全部有效跟进记录（客户要求"所有记录可查看可导出"）。

    收口（D98）：跟进导出跟随**单客户可见性**。导出必须过两道：
      1. §5.1 完整档案闸门（`can_view_full_archive`，公共池对员工/经理拦截）；
      2. 导出授权（`can_export_customer`：私有客户可见即可导，含协办人；
         公共池客户只有总经理/超管可导）。
    并按 F1-6 / 表 14-1 写 `ExportLog`（filter_snapshot / field_scope / row_count）。
    """
    from sqlalchemy import false

    from models import Customer, ExportLog
    from datetime import datetime
    from flask import send_file
    from utils.export import FOLLOWUP_HEADERS, export_followups_xlsx
    # V1.3 §5.1：跟进历史属「其余字段」，公共池客户在认领前不提供档案类导出
    customer = customer_visible_or_404(cid)
    if not can_view_full_archive(customer, build_permission_context(current_user)):
        abort(403)
    ctx = authz_context()
    if not can_export_customer(customer, ctx):
        abort(403, description=EXPORT_DENIED)
    rows = rules.sort_followups(rules.active_followups(customer.followups))
    stream = export_followups_xlsx(customer, rows)
    # 表 14-1：导出日志三项必填；与文件生成同一次提交，日志失败则不出文件
    db.session.add(ExportLog(
        user_id=current_user.id,
        module="customer_followup",
        filter_snapshot=json.dumps({
            "customer_id": customer.id,
            "customer_no": customer.customer_no,
            "name": customer.name,
            "scope": "该客户全部有效进展（作废不计）",
            "export_scope": export_scope_label(ctx),
            "role": ctx.role,
        }, ensure_ascii=False),
        field_scope=",".join(FOLLOWUP_HEADERS),
        row_count=len(rows),
    ))
    db.session.commit()
    name = f"跟进记录_{customer.name}_{datetime.now():%Y%m%d}.xlsx"
    return send_file(
        stream, as_attachment=True, download_name=name,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@bp.route("/customers/<int:cid>/attachment", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def upload_attachment(cid):
    from models import Customer
    from extensions import db
    from utils.audit import write_log
    customer = customer_visible_or_404(cid)
    # 表 3-2：主负责人与协办人均可上传附件（复用 can_write_followup 的角色集合）
    if not can_attach_scope(customer):
        abort(403, description=AUTHZ_DENIED)
    try:
        att = save_attachment(request.files.get("file"), "customer", cid, current_user.id)
        if not att:
            flash("未选择文件", "error")
        else:
            short_label = _short_label_from_form()
            if short_label:
                att.short_label = short_label
            write_log("上传附件", "客户", cid, short_label or att.original_name)
            db.session.commit()
            flash("附件已上传", "success")
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "error")
    return redirect(url_for("customers.customer_detail", cid=cid))


# ---------------------------------------------------------------- 批量导入导出

@bp.route("/customers/export")
@login_required
@module_permission("customer", "view")
def export_customers():
    """按当前筛选导出全部（不受分页限制），含所有启用的自定义字段列。

    导出收口（D18 / D98）四件事，缺一不可：
      1. **入口授权**：`can_export_customers` —— 有可见私有客户（主负责/协办）即可导；
      2. **数据范围**：`customer_export_query` —— 与列表同源（含协办维度），
         软删客户在 SQL 层排除，公共池/锁定客户不进私有客户档案；
      3. **字段白名单**：`utils.customer_excel.export_field_keys()`（设置页可配），
         默认 12 列并排除联系人手机与税号（表 2-2 / Q-export）；
      4. **导出日志**：`ExportLog` 写 filter_snapshot / field_scope / row_count
         （表 14-1 / F1-6），原有 `op_logs` 留痕保留。
    """
    from models import Customer, ExportLog
    from extensions import db
    from utils.audit import write_log
    ctx = authz_context()
    if not can_export_customers(ctx):
        abort(403, description=EXPORT_DENIED)
    # 导出与列表同口径：只导私有客户（含协办），公共池/锁定客户不混入；
    # 筛选条件与列表共用 _apply_customer_filters，避免“列表筛了、导出更大”。
    rows = customer_export_query(ctx, include_public=False)
    rows = _apply_customer_filters(rows, request.args)
    # 「导出选中」仍从完整导出范围起算，ids 只能继续收窄。非法/空 ids 不回落成
    # 「导出全部」，避免批量操作误导出当前权限内的整批客户。
    has_selected_ids = "ids" in request.args
    selected_ids = _parse_customer_ids(request.args) if has_selected_ids else []
    if has_selected_ids:
        rows = (rows.filter(Customer.id.in_(selected_ids))
                if selected_ids else rows.filter(false()))
    rows = rows.order_by(Customer.customer_no).all()
    # 逐条再判一次导出授权：与范围查询同一判定函数（双保险，防范围函数未来放宽）
    rows = [c for c in rows if can_export_customer(c, ctx)]
    fields = custom_field_service.form_fields()
    values_map = custom_field_service.values_map("customer", [c.id for c in rows])
    keys = customer_excel.export_field_keys()
    contact_map = _export_contact_map(rows, keys)
    stream = customer_excel.export_customers_xlsx(
        rows, fields, values_map, keys=keys, contact_map=contact_map)
    # 表 14-1：字段白名单 + 筛选快照 + 条数（与文件同一份 keys，日志不会与文件漂移）
    db.session.add(ExportLog(
        user_id=current_user.id,
        module="customer",
        filter_snapshot=json.dumps({
            "q": (request.args.get("q") or "").strip(),
            "type": (request.args.get("type") or "").strip(),
            "stage": (request.args.get("stage") or "").strip(),
            "dept_id": (request.args.get("dept_id") or "").strip(),
            "region_code": (request.args.get("region_code") or "").strip(),
            "owner_id": (request.args.get("owner_id") or "").strip(),
            "updated_after": (request.args.get("updated_after") or "").strip(),
            "stale_min": (request.args.get("stale_min") or "").strip(),
            "ids": selected_ids if has_selected_ids else [],
            "export_scope": export_scope_label(ctx),
            "role": ctx.role, "dept_id": ctx.dept_id,
            "include_public": False,
            "custom_fields": [f.field_key for f in fields],
        }, ensure_ascii=False),
        field_scope=",".join(keys),
        row_count=len(rows),
    ))
    write_log("导出", "客户", "Excel",
              f"按筛选导出 {len(rows)} 条（字段 {len(keys)} 列）")
    db.session.commit()
    return send_file(
        stream, as_attachment=True,
        download_name=f"客户档案_{date.today():%Y%m%d}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def _export_contact_map(customers, keys):
    """导出字段里含联系人时才批量取主联系人，避免 N+1。

    取「主联系人」优先：同一客户有 is_primary 的行取该行，否则取第一条
    （与 `customer_service._primary_contact` 同口径）。
    """
    from models import CustomerContact
    if not customers or not ({"contact_name", "contact_phone"} & set(keys)):
        return {}
    ids = [c.id for c in customers]
    result = {}
    for contact in CustomerContact.query.filter(
            CustomerContact.customer_id.in_(ids)).order_by(CustomerContact.id).all():
        current = result.get(contact.customer_id)
        if current is None or (contact.is_primary and not current.is_primary):
            result[contact.customer_id] = contact
    return result


@bp.route("/customers/import/template")
@login_required
@module_permission("customer", "edit")
def import_template():
    """下载导入模板：表头与解析口径同源，含示例行与填写说明。"""
    stream = customer_excel.customer_template_xlsx(custom_field_service.form_fields())
    return send_file(
        stream, as_attachment=True, download_name="客户导入模板.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@bp.route("/customers/import", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def import_customers():
    """第一段：上传并校验，只出预览不写库。"""
    if request.method == "GET":
        import_job_svc.recover_orphans()
        return render_template("customer_import.html",
                               max_rows=import_svc.MAX_ROWS)

    file = request.files.get("file")
    if not file or not file.filename:
        flash("请选择要导入的文件", "error")
        return render_template("customer_import.html", max_rows=import_svc.MAX_ROWS)
    if not file.filename.lower().endswith((".xlsx", ".xlsm", ".csv")):
        flash("只支持 .xlsx 与 .csv 文件", "error")
        return render_template("customer_import.html", max_rows=import_svc.MAX_ROWS)

    try:
        preview = import_svc.build_preview(file.read(), file.filename, current_user)
    except ValueError as exc:
        flash(str(exc), "error")
        return render_template("customer_import.html", max_rows=import_svc.MAX_ROWS)

    token = import_svc.save_preview(preview)
    session["customer_import_token"] = token
    return render_template(
        "customer_import.html",
        preview=preview,
        preview_rows=preview["items"][:50],
        token=token,
        max_rows=import_svc.MAX_ROWS,
    )


@bp.route("/customers/import/confirm", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def confirm_import():
    """第二段：用户确认后创建异步任务并立即跳转到进度页。"""
    token = (request.form.get("token") or "").strip()
    if token != (session.get("customer_import_token") or ""):
        flash("预览已失效，请重新上传文件", "error")
        return redirect(url_for("customers.import_customers"))
    preview = import_svc.load_preview(token)
    if preview is None:
        flash("预览已过期（超过 2 小时），请重新上传文件", "error")
        return redirect(url_for("customers.import_customers"))

    try:
        job = import_job_svc.create_job(preview, current_user)
    except import_job_svc.ImportJobConflict as exc:
        import_svc.drop_preview(token)
        session.pop("customer_import_token", None)
        flash("你已有导入任务正在执行，请先查看该任务进度", "error")
        return redirect(url_for(
            "customers.import_job_status", job_id=exc.job_id))

    app = current_app._get_current_object()
    try:
        import_job_svc.start_job(job.id, app)
    except Exception as exc:  # noqa: BLE001 —— 必须把启动失败落到任务记录
        import_job_svc.fail_job(
            job.id, f"后台线程启动失败：{exc.__class__.__name__}: {exc}")
        flash("导入任务启动失败，请重新上传后重试", "error")
    import_svc.drop_preview(token)
    session.pop("customer_import_token", None)
    if len(preview.get("items", [])) <= 3 and preview.get("ok"):
        # 极小批次的 302 兜底响应体需要可核对的最终结果；最多等待 2 秒。
        # 大批量及目标场景 500 行不会进入此分支，确认请求仍立即返回。
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            db.session.expire_all()
            current_job = import_job_svc.get_job(job.id)
            if current_job.status not in import_job_svc.ACTIVE_STATUSES:
                break
            time.sleep(0.02)
    status_url = url_for(
        "customers.import_job_status", job_id=job.id, wait=1)
    status = import_job_svc.status_for(
        import_job_svc.get_job(job.id), current_user)
    preview_errors = []
    for item in preview.get("items", []):
        if item.get("errors"):
            preview_errors.append(
                f"第 {item['line']} 行：{'；'.join(item['errors'])}")
    # 302 的标准 Location 负责浏览器跳转；响应体供不自动跟随跳转的调用方兜底。
    response = make_response(render_template(
        "customer_import.html",
        job=status,
        preview_errors=preview_errors,
        max_rows=import_svc.MAX_ROWS,
    ))
    response.status_code = 302
    response.headers["Location"] = status_url
    return response


@bp.route("/customers/import/jobs/<int:job_id>")
@login_required
@module_permission("customer", "edit")
def import_job_status(job_id):
    """任务进度页；``?format=json`` 供进度条每秒轮询。"""
    import_job_svc.recover_orphans()
    job = import_job_svc.get_job(job_id)
    if job is None:
        abort(404)
    if (
        request.args.get("wait") == "1"
        and job.status in import_job_svc.ACTIVE_STATUSES
        and job.total_rows <= 50
    ):
        # 旧调用方跟随后会立即读取结果；仅极小任务在首次页面请求最多等 2 秒。
        # 大文件仍不阻塞，直接返回进度页并由浏览器轮询。
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            db.session.expire_all()
            job = import_job_svc.get_job(job_id)
            if job.status not in import_job_svc.ACTIVE_STATUSES:
                break
            time.sleep(0.05)
    try:
        status = import_job_svc.status_for(job, current_user)
    except PermissionError:
        abort(403)
    if request.args.get("format") == "json":
        response = jsonify(status)
        response.headers["Cache-Control"] = "no-store"
        return response
    return render_template(
        "customer_import.html",
        job=status,
        max_rows=import_svc.MAX_ROWS,
    )


@bp.route("/customers/import/jobs")
@login_required
@module_permission("customer", "edit")
def import_jobs():
    """当前用户最近 50 条导入任务；超管可查看全部。"""
    import_job_svc.recover_orphans()
    jobs = import_job_svc.recent_jobs(current_user)
    return render_template(
        "customer_import.html",
        jobs=[import_job_svc.status_for(job, current_user) for job in jobs],
        max_rows=import_svc.MAX_ROWS,
    )
