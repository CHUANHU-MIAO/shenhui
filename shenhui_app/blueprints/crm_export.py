"""公共客户池导出（D98）。

口径（已与客户确认，2026-12-09）：
* **只有总经理 / 超管**可以导出公共池；员工 / 部门经理即使能在
  `/crm/public` 看到脱敏列表，也一律 403（前端按钮同样只对他们渲染）；
* 导出范围是 `pool_status='public'` 且未软删的客户，**不含 locked**；
  板块闸门复用 `utils.customer_scope.public_query`（GM/SUPER 本身不受限，
  但保持与列表同一口径，未来若放宽角色不会出现两套规则）；
* 字段沿用客户导出白名单（`utils/customer_excel.py`），
  导出日志写入 `ExportLog`（操作人 / 范围 / 行数），与私有客户导出同口径。

本模块只做参数校验、权限转发与响应组装（AGENTS §2.2/§2.3）：
权限判定在 `can_export_public_pool`（本文件唯一入口）与 `public_query`，
业务口径不复制到模板。
"""
import json
from datetime import date

from flask import Blueprint, abort, request, send_file
from flask_login import current_user, login_required

from config import crm_enabled
from decorators import module_permission
from domain.context import GM, SUPER, PermissionContext
from extensions import db
from models import Customer, CustomerContact, ExportLog
from services import custom_field_service
from utils import customer_excel
from utils.audit import write_log
from utils.context_factory import build_permission_context
from utils.customer_scope import public_query

bp = Blueprint("crm_export", __name__)

# 公共池导出的唯一授权口径（与模板显隐、路由 403 共用同一句话）
PUBLIC_EXPORT_DENIED = "公共客户池仅总经理/超管可导出（D98）"


def can_export_public_pool(ctx: PermissionContext) -> bool:
    """公共池导出资格：仅总经理 / 超管（服务端强制，授权点不放宽）。"""
    return ctx.role in (GM, SUPER)


def _contact_map(customers, keys):
    """导出字段含联系人时批量取主联系人，避免 N+1（与私有导出同口径）。"""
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


@bp.route("/crm/public/export")
@login_required
@module_permission("customer", "view")
def public_export():
    """导出公共池（`pool_status='public'`，不含 locked / 软删），仅 GM/SUPER。

    路径 `/crm/public/export` 与 `/crm/public/<int:cid>` 的 POST 路由不冲突
    （int 转换器不会匹配 `export`）。字段白名单与导出日志与私有导出同口径。
    """
    if not crm_enabled():
        abort(404)
    ctx = build_permission_context(current_user)
    if not can_export_public_pool(ctx):
        abort(403, description=PUBLIC_EXPORT_DENIED)

    q = (request.args.get("q") or "").strip()
    region = (request.args.get("region") or "").strip()
    # public_query 已保证：未软删 + pool_status='public' + 板块闸门；
    # locked 是另一个池状态，天然不会进入结果集。
    rows = (
        public_query(q, region, ctx=ctx)
        .order_by(Customer.customer_no)
        .all()
    )
    fields = custom_field_service.form_fields()
    values_map = custom_field_service.values_map("customer", [c.id for c in rows])
    keys = customer_excel.export_field_keys()
    stream = customer_excel.export_customers_xlsx(
        rows, fields, values_map, keys=keys,
        contact_map=_contact_map(rows, keys),
    )
    # 表 14-1 / F1-6：字段白名单 + 筛选快照 + 条数，与文件同一份 keys
    db.session.add(ExportLog(
        user_id=current_user.id,
        module="crm_public_pool",
        filter_snapshot=json.dumps({
            "q": q,
            "region": region,
            "pool_status": "public",
            "include_locked": False,
            "export_scope": ("超管-全部公共池客户" if ctx.role == SUPER
                             else "总经理-全部公共池客户"),
            "role": ctx.role,
        }, ensure_ascii=False),
        field_scope=",".join(keys),
        row_count=len(rows),
    ))
    write_log("导出", "公共客户池", "Excel",
              f"导出公共池 {len(rows)} 条（字段 {len(keys)} 列）")
    db.session.commit()
    return send_file(
        stream, as_attachment=True,
        download_name=f"公共客户池_{date.today():%Y%m%d}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
