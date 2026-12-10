"""客户表单即时查重接口（新建 / 编辑客户时输入即校验）。

职责边界（AGENTS §2.2 / §2.3）
------------------------------
路由只做三件事：把请求体收敛成查重入参、转发 ``customer.view`` 权限、
把 ``DuplicateResult`` 组装成**脱敏**响应。查重规则（表7-1 五维、两级处置、
归一算法、阈值与阻断开关）**全部**来自 ``utils.customer_duplicate.detect``，
本模块不复制任何一条规则；服务端保存时的强制查重仍在 ``customer_service``，
本接口只是把同一结论提前到输入阶段展示。

响应契约（与前端 ``static/js/customer-dup-check.js`` 约定）
----------------------------------------------------------
``POST /api/customers/dup-check``，JSON 入参::

    {name, tax_no, phone, region, address, customer_type, exclude_id}

出参::

    {
      "candidates": [{"name", "customer_no", "status", "pool_status",
                      "reason", "match_dimension"}],   # 阻断级（禁用提交）
      "warnings":   [同上]                              # 提示级（需关系说明）
    }

- ``status`` 是**处置级别**：``blocked``（阻断）或 ``warning``（提示），
  与 ``detect()`` 返回的两个列表一一对应；它不是客户自己的 ``status`` 字段
  （``_summary()`` 不提供该字段，这里也不额外查库）。
- ``match_dimension`` 是机器可读维度名（``name`` / ``tax_no`` / ``phone`` /
  ``address`` / ``pool_or_deleted`` …），``reason`` 是人可读说明（含「已删除 /
  公共池」的处置指引）。
- **敏感字段不出网关**：税号、电话、地址、备注、联系人一律不回传；候选只有
  上述六个字段（``detect._summary`` 里的 ``type`` / ``region`` 也不透出）。

权限
----
未登录 401、无 ``customer.view`` 403（由 ``module_permission`` 服务端强制，
前端隐藏提示框不构成权限控制）。本模块的 401/403 以 JSON 返回，避免前端
在 ``fetch`` 里拿到整页错误 HTML。
"""
from flask import Blueprint, jsonify, request

from decorators import module_permission
from utils import customer_duplicate as duplicate

bp = Blueprint("dupcheck", __name__)

# 表单即时提示只需要少量候选；detect 对 blockers / warnings 各自截断到 limit。
CANDIDATE_LIMIT = 5

# 入参键与截断长度：与客户表列宽同量级，防止超长串打库。
# phone 落到 detect 的 PHONE_FIELDS（"phone" 在清单内）口径内。
FIELD_LIMITS = {
    "name": 255, "tax_no": 32, "phone": 64,
    "region": 64, "address": 255, "customer_type": 32,
}
# detect 允许由旧字典值 type 派生客户分类（resolve_customer_type 的既有口径）。
LEGACY_TYPE_FIELD = "type"

CUSTOMER_TYPES = (
    duplicate.ENTERPRISE, duplicate.INDIVIDUAL, duplicate.GOVERNMENT,
)

STATUS_BLOCKED = "blocked"
STATUS_WARNING = "warning"

UNAUTHENTICATED_MESSAGE = "请先登录"
FORBIDDEN_MESSAGE = "当前账号无权查看客户档案"
INVALID_BODY_MESSAGE = "请求格式不正确，需提交 JSON 对象"


@bp.errorhandler(401)
def _unauthorized(_error):
    """未登录：JSON 401（不返回整页错误 HTML，前端可静默降级）。"""
    return jsonify({"error": UNAUTHENTICATED_MESSAGE}), 401


@bp.errorhandler(403)
def _forbidden(_error):
    """无 customer.view：JSON 403（服务端强制，前端提示框只是观感）。"""
    return jsonify({"error": FORBIDDEN_MESSAGE}), 403


def _payload():
    """取请求体：优先 JSON 对象，其次表单编码（无 JS 的调用方也能用）。"""
    body = request.get_json(silent=True)
    if body is None:
        body = request.form.to_dict()
    return body


def _text(raw, limit=255):
    """收敛单个入参：字符串化、去首尾空白、截断到列宽量级。"""
    if raw is None:
        return ""
    return str(raw).strip()[:limit]


def _customer_type(raw):
    """客户分类收敛：显式三值直通，历史字典值走 detect 的同一映射函数。

    这里**不复制**中文标签 → 三类的映射（唯一口径是
    ``duplicate.customer_type_of``，与 ``build_customer`` / ``detect`` 同源）。
    """
    value = _text(raw, 32)
    if not value or value in CUSTOMER_TYPES:
        return value
    return duplicate.customer_type_of(value) or value


def _exclude_id(raw):
    """编辑态排除自身；非法值按「不排除」处理（不因提示接口报错阻断录入）。"""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _candidate(item, status):
    """脱敏候选：只给六个约定字段，税号 / 电话 / 地址 / 备注一律不透出。"""
    reason = item.get("dimension_label") or item.get("dimension") or "疑似重复"
    detail = (item.get("detail") or "").strip()
    if detail:
        reason = f"{reason}：{detail}"
    if item.get("is_deleted"):
        reason = f"{reason}｜档案已删除，可申请恢复"
    elif item.get("pool_status") in ("public", "locked"):
        reason = f"{reason}｜在公共客户池，可申请认领"
    return {
        "name": item.get("name") or "",
        "customer_no": item.get("customer_no") or "",
        "status": status,
        "pool_status": item.get("pool_status") or "",
        "reason": reason,
        "match_dimension": item.get("dimension") or "",
    }


def _result_payload(result):
    return {
        "candidates": [_candidate(item, STATUS_BLOCKED) for item in result.blockers],
        "warnings": [_candidate(item, STATUS_WARNING) for item in result.warnings],
    }


@bp.route("/api/customers/dup-check", methods=["POST"])
@module_permission("customer", "view")
def dup_check():
    """输入即时查重：返回阻断级候选与提示级相似客户（均已脱敏）。"""
    body = _payload()
    if not isinstance(body, dict):
        return jsonify({"error": INVALID_BODY_MESSAGE}), 400

    data = {key: _text(body.get(key), limit)
            for key, limit in FIELD_LIMITS.items()}
    if not data["customer_type"]:
        data["customer_type"] = _customer_type(body.get(LEGACY_TYPE_FIELD))
    else:
        data["customer_type"] = _customer_type(data["customer_type"])

    # 一条有效输入都没有时不打库：既省查询，也避免地址/电话空扫全表。
    if not any((data["name"], data["tax_no"], data["phone"], data["address"])):
        return jsonify({"candidates": [], "warnings": []})

    result = duplicate.detect(
        data,
        exclude_id=_exclude_id(body.get("exclude_id")),
        limit=CANDIDATE_LIMIT,
        with_warnings=True,
    )
    return jsonify(_result_payload(result))
