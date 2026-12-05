"""只读数据接口 /api/v1：给客户方的 BI / OA / 第三方系统取实时数据。

设计口径（详见 docs/二次开发指南.md）：

- **只读**：只暴露 GET。写入仍走系统界面，保证操作日志与审计链完整。
  真要写数据，请对方在自己的系统里做，通过新增蓝图实现（源码已交付）。
- **令牌认证**：`Authorization: Bearer <token>`（也接受 `X-API-Token`）。
  令牌在「系统设置 → 数据接口」生成 / 停用，关闭开关后所有接口立刻返回 403。
- **数据范围**：可在设置里限定为某个部门；留空表示全公司。
  客户列表与内部页面共用 `customer_query` 权限上下文：只返回私有客户，
  不含公共池、锁定客户与软删客户，且同样按 `is_deleted` 过滤。
- **增量同步**：所有列表支持 `updated_since`，按 `updated_at` 取变更，
  返回里的 `server_time` 可直接作为下次的传入值。
- **金额**：一律返回两位小数的**字符串**，避免对方用浮点把分算丢。
- **限流**：每个令牌每分钟 120 次，超出返回 429。
"""
import hmac
import time
from collections import deque
from datetime import datetime, timezone
from functools import wraps

from flask import Blueprint, jsonify, request
from flask_login import current_user
from sqlalchemy.orm import joinedload

from config import crm_enabled, crm_sales_dept_ids
from domain.context import GM, PermissionContext
from extensions import db
from models import Contract, Customer, ExpiryItem, Supplier, get_setting
from utils import money
from utils.context_factory import build_permission_context
from utils.customer_scope import customer_query

bp = Blueprint("api", __name__, url_prefix="/api/v1")

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
RATE_LIMIT_PER_MINUTE = 120

#: 令牌尾号 -> 最近一分钟的请求时间戳（单实例内存计数，重启即清）
_hits = {}


# ---------------------------------------------------------------- 基础件
def _err(message, status, code):
    return jsonify({"error": message, "code": code}), status


def _ok(data, page=None, size=None, total=None):
    payload = {"data": data}
    if page is not None:
        payload.update({"page": page, "size": size, "total": total})
    payload["server_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return jsonify(payload)


def _rate_limited(key):
    bucket = _hits.setdefault(key, deque())
    now = time.time()
    while bucket and now - bucket[0] > 60:
        bucket.popleft()
    if len(bucket) >= RATE_LIMIT_PER_MINUTE:
        return True
    bucket.append(now)
    return False


def token_required(fn):
    """校验接口开关、令牌与频率。失败一律返回 JSON，不跳登录页。"""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if str(get_setting("api_enabled", "0")) != "1":
            return _err("数据接口未启用", 403, "api_disabled")
        expected = (get_setting("api_token", "") or "").strip()
        if not expected:
            return _err("尚未生成接口令牌", 403, "token_missing")
        header = request.headers.get("Authorization", "")
        given = (
            header[7:].strip()
            if header.lower().startswith("bearer ")
            else (request.headers.get("X-API-Token") or "").strip()
        )
        if not given or not hmac.compare_digest(given, expected):
            return _err("令牌无效", 401, "invalid_token")
        if _rate_limited(expected[-8:]):
            return _err("请求过于频繁（每分钟上限 %d 次）" % RATE_LIMIT_PER_MINUTE,
                        429, "rate_limited")
        return fn(*args, **kwargs)

    return wrapper


def _paging():
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(request.args.get("size", DEFAULT_PAGE_SIZE))
    except (TypeError, ValueError):
        size = DEFAULT_PAGE_SIZE
    return page, max(1, min(size, MAX_PAGE_SIZE))


def _since():
    """解析 updated_since：接受 YYYY-MM-DD 或 'YYYY-MM-DD HH:MM:SS'。"""
    raw = (request.args.get("updated_since") or "").strip()
    if not raw:
        return None
    text = raw.replace("Z", "+00:00").replace("/", "-")
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _scoped(query, model):
    """按接口令牌绑定的部门过滤；未配置部门即全公司。"""
    dept = (get_setting("api_scope_dept", "") or "").strip()
    if dept.isdigit():
        query = query.filter(model.dept_id == int(dept))
    return query


def _api_permission_context():
    """构造只读接口的权限上下文。

    接口用共享令牌认证，令牌本身不映射到具体员工：
    - 请求若带已登录会话，按该用户真实权限收敛（只会更窄，不会更宽）；
    - 否则退回系统只读上下文（GM 语义，对应设置里的「全公司」），
      客户查询仍必须走 `customer_query`：只返回私有客户，不含公共池、
      锁定客户和软删客户。令牌的部门范围继续由 `_scoped()` 在 SQL 层收敛。
    """
    if current_user.is_authenticated:
        return build_permission_context(current_user)
    return PermissionContext.build(
        user_id=0, dept_id=None, role=GM,
        sales_dept_ids=crm_sales_dept_ids(), crm_enabled=crm_enabled(),
    )


def _page(query, model, order_col=None):
    """统一的分页 + 增量 + 计数，返回 (rows, page, size, total)。"""
    page, size = _paging()
    since = _since()
    query = _scoped(query, model)
    if since is not None and hasattr(model, "updated_at"):
        query = query.filter(model.updated_at >= since)
    total = query.count()
    rows = (
        query.order_by(order_col if order_col is not None else model.id)
        .offset((page - 1) * size)
        .limit(size)
        .all()
    )
    return rows, page, size, total


def _d(value):
    return value.isoformat() if value else None


def _dt(value):
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else None


# ---------------------------------------------------------------- 端点
@bp.get("/ping")
def ping():
    """探活：不需要令牌，便于对方定时检查服务是否在线。"""
    return _ok([])


@bp.get("/contracts")
@token_required
def list_contracts():
    query = Contract.query.options(
        joinedload(Contract.customer), joinedload(Contract.supplier)
    )
    status = (request.args.get("status") or "").strip()
    if status:
        query = query.filter(Contract.status == status)
    ctype = (request.args.get("type") or "").strip()
    if ctype:
        query = query.filter(Contract.type == ctype)
    rows, page, size, total = _page(query, Contract)
    data = [
        {
            "id": c.id,
            "contract_no": c.contract_no,
            "name": c.name,
            "type": c.type,
            "customer_id": c.customer_id,
            "customer_name": c.customer.name if c.customer else None,
            "supplier_id": c.supplier_id,
            "supplier_name": c.supplier.name if c.supplier else None,
            "counterparty": c.counterparty,
            "amount": money.to_text(c.amount),
            "sign_date": _d(c.sign_date),
            "start_date": _d(c.start_date),
            "end_date": _d(c.end_date),
            "status": c.status,
            "region": c.region,
            "owner_name": c.owner_name,
            "dept_id": c.dept_id,
            "updated_at": _dt(c.updated_at),
        }
        for c in rows
    ]
    return _ok(data, page, size, total)


@bp.get("/customers")
@token_required
def list_customers():
    # 与内部页面同一数据范围函数：服务端强制权限 + 软删过滤，禁止裸 Customer.query。
    query = customer_query(_api_permission_context())
    status = (request.args.get("status") or "").strip()
    if status:
        query = query.filter(Customer.status == status)
    rows, page, size, total = _page(query, Customer)
    data = [
        {
            "id": c.id,
            "customer_no": c.customer_no,
            "name": c.name,
            "credit_code": c.credit_code,
            "type": c.type,
            "industry": c.industry,
            "region": c.region,
            "level": c.level,
            "status": c.status,
            "address": c.address,
            "owner_name": c.owner_name,
            "dept_id": c.dept_id,
            "updated_at": _dt(c.updated_at),
        }
        for c in rows
    ]
    return _ok(data, page, size, total)


@bp.get("/suppliers")
@token_required
def list_suppliers():
    query = Supplier.query
    status = (request.args.get("status") or "").strip()
    if status:
        query = query.filter(Supplier.status == status)
    rows, page, size, total = _page(query, Supplier)
    data = [
        {
            "id": s.id,
            "supplier_no": s.supplier_no,
            "name": s.name,
            "credit_code": s.credit_code,
            "region": s.region,
            "category": s.category,
            "contact": s.contact,
            "phone": s.phone,
            "address": s.address,
            "status": s.status,
            "owner_name": s.owner_name,
            "dept_id": s.dept_id,
            "updated_at": _dt(s.updated_at),
        }
        for s in rows
    ]
    return _ok(data, page, size, total)


@bp.get("/expiry-items")
@token_required
def list_expiry_items():
    query = ExpiryItem.query
    status = (request.args.get("status") or "").strip()
    if status:
        query = query.filter(ExpiryItem.status == status)
    rows, page, size, total = _page(query, ExpiryItem)
    data = [
        {
            "id": e.id,
            "item_no": e.item_no,
            "name": e.name,
            "category": e.category,
            "cert_no": e.cert_no,
            "issuer": e.issuer,
            "holder": e.holder,
            "issue_date": _d(e.issue_date),
            "expiry_date": _d(e.expiry_date),
            "status": e.status,
            "owner_name": e.owner_name,
            "dept_id": e.dept_id,
            "updated_at": _dt(e.updated_at),
        }
        for e in rows
    ]
    return _ok(data, page, size, total)


# ---------------------------------------------------------------- 令牌生成
def generate_token():
    """生成新令牌（超管在设置页点「重新生成」时调用）。旧令牌立即失效。"""
    import secrets

    return "shk_" + secrets.token_urlsafe(32)
