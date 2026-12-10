"""客户进展与健康度：可配置维度、规则评分、建议与停滞预警。

健康度维度存于 ``health_rule_config``：管理员可增删、改名、启停、调权重，
并为每条维度配置独立参数。``metric`` 只决定评分算法，首批支持
``followup_freq / stale_days / stage / deal``；同一指标可配置多条维度。

表里尚无维度行时，服务返回内置四维的虚拟默认值，不因只读访问写库。首次
新增/编辑/删除时才一次性落库四个默认维度，避免只写一行导致其余维度丢失。
旧 ``threshold`` / ``level_boundary`` 字段继续兼容读取，旧函数
``snapshot()`` / ``save_health_config()`` 仍保留。
"""
from datetime import date, datetime, timedelta
import json
import math
import uuid

from config import crm_followup_recent_days, crm_stale_days
from domain.customer import STAGE_DEAL, STAGE_DEFAULT, STAGE_INTENT
from extensions import db
from models import Customer, CustomerFollowup, HealthRuleConfig


# ---------------------------------------------------------------------------
# 维度定义与默认值（唯一来源）
#
# 维度顺序 = 看板展示顺序，也 = 默认权重顺序（跟进频次→停滞天数→阶段→成交情况）。
# 这些常量是「表里查不到时的回退值」，模板统一从这里取，避免多处复制数字。
# ---------------------------------------------------------------------------
DIMENSIONS = ("followup_freq", "stale_days", "stage", "deal")
SUPPORTED_METRICS = DIMENSIONS
DIMENSION_LABELS = {
    "followup_freq": "跟进频次",
    "stale_days": "停滞天数",
    "stage": "阶段",
    "deal": "成交情况",
}
DIMENSION_HINTS = {
    "followup_freq": "按本维度窗口统计有效进展条数，达到本维度目标条数即满分。",
    "stale_days": "距最近一次进展的天数：满分天数内满分，减半天数内线性减半，归零天数外计零。",
    "stage": "当前阶段与推进程度：成交满分、意向次之、线索较低，流失/停业/无效计零。",
    "deal": "成交距今天数在窗口内，或当前处于成交阶段 → 满分；否则计零。",
}
METRIC_LABELS = dict(DIMENSION_LABELS)
METRIC_HINTS = dict(DIMENSION_HINTS)

# 默认权重（客户确认：跟进频次 40 / 停滞天数 25 / 阶段 20 / 成交情况 15）
DEFAULT_WEIGHTS = {
    "followup_freq": 40.0,
    "stale_days": 25.0,
    "stage": 20.0,
    "deal": 15.0,
}
# 每维度一个主阈值：
#   followup_freq → 目标有效进展条数（达到即满分）
#   deal         → 成交时效窗口（天）
#   stale_days / stage 不直接使用主阈值（停滞用三段 level_boundary）
DEFAULT_THRESHOLDS = {
    "followup_freq": 4.0,
    "deal": 180.0,
}
# 停滞天数三段：满分天数 / 减半天数 / 归零天数（V1.3 §12.4 默认 7 / 30 / 60）
DEFAULT_STALE_BANDS = (7.0, 30.0, 60.0)
# 分级边界：健康 / 关注 / 预警；第四档「停滞」为最低档（V1.3 §12.4 默认 80 / 60 / 40）
DEFAULT_LEVELS = (80.0, 60.0, 40.0)

# ``level`` 维度行承载分级边界；其余维度行承载权重/阈值/停滞三段。
LEVEL_DIMENSION = "level"
LEVEL_LABELS = ("健康", "关注", "预警", "停滞")

# 阶段维度默认系数（占维度权重的比例）
STAGE_FACTORS = {
    STAGE_DEAL: 1.0,
    STAGE_INTENT: 0.7,
    STAGE_DEFAULT: 0.4,
}


def _parse_floats(text):
    """把 "80,60,40" 之类的逗号串解析成 float 列表；非法返回空列表。"""
    if text is None:
        return []
    out = []
    for token in str(text).replace("，", ",").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            out.append(float(token))
        except (TypeError, ValueError):
            return []
    return out


def _parse_params(text):
    """解析 ``params`` JSON 对象；空值或脏值返回空字典。"""
    if not text:
        return {}
    try:
        value = json.loads(text) if isinstance(text, str) else text
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _as_number(value, default, *, positive=False):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number) or (positive and number <= 0):
        return default
    return int(number) if number.is_integer() else number


def _default_params(metric):
    """返回一个指标算法的默认参数（新对象，调用方可修改）。"""
    if metric == "followup_freq":
        return {
            "target": DEFAULT_THRESHOLDS["followup_freq"],
            "window_days": float(crm_followup_recent_days()),
        }
    if metric == "stale_days":
        return {
            "full_days": DEFAULT_STALE_BANDS[0],
            "half_days": DEFAULT_STALE_BANDS[1],
            "zero_days": DEFAULT_STALE_BANDS[2],
        }
    if metric == "deal":
        return {"window_days": DEFAULT_THRESHOLDS["deal"]}
    return {}


def _normalize_params(metric, params=None, *, strict=False):
    """把一条维度的参数规范为完整字典；缺项回退 DEFAULT_*。"""
    if metric not in SUPPORTED_METRICS:
        if strict:
            raise ValueError("指标必须是 followup_freq/stale_days/stage/deal 之一")
        return {}
    incoming = _parse_params(params)
    result = _default_params(metric)
    if metric == "stage":
        return result

    if metric == "followup_freq":
        for key in ("target", "window_days"):
            default = result[key]
            raw = incoming.get(key)
            if strict and raw not in (None, ""):
                number = _num(raw)
                if number is None or not math.isfinite(number) or number <= 0:
                    raise ValueError("跟进频次目标与窗口必须是正数")
            value = _as_number(raw, default, positive=True)
            result[key] = value
        return result

    if metric == "deal":
        default = result["window_days"]
        raw = incoming.get("window_days")
        if strict and raw not in (None, ""):
            number = _num(raw)
            if number is None or not math.isfinite(number) or number <= 0:
                raise ValueError("成交窗口天数必须是正数")
        value = _as_number(raw, default, positive=True)
        result["window_days"] = value
        return result

    keys = ("full_days", "half_days", "zero_days")
    values = [
        _as_number(incoming.get(key), result[key], positive=True)
        for key in keys
    ]
    if not (values[0] < values[1] < values[2]):
        if strict:
            raise ValueError("停滞三档必须满足：满分天数 < 减半天数 < 归零天数")
        return _default_params(metric)
    return dict(zip(keys, values))


def _legacy_params(row, metric):
    """把 0017 之前的 threshold/level_boundary 转成维度参数。"""
    legacy = {}
    if metric in ("followup_freq", "deal") and row.threshold is not None:
        key = "target" if metric == "followup_freq" else "window_days"
        legacy[key] = row.threshold
    if metric == "stale_days":
        bands = _parse_floats(row.level_boundary)
        if len(bands) >= 3 and bands[0] < bands[1] < bands[2]:
            legacy.update(
                full_days=bands[0], half_days=bands[1], zero_days=bands[2]
            )
    return legacy


def _row_metric(row):
    metric = (getattr(row, "metric", None) or "").strip()
    if metric:
        return metric
    # 兼容 0017 之前在 create_all 库中直接创建的旧四维行；迁移本身仍负责
    # 生产库回填，这不是对“列不存在”的运行时桥接。
    return row.dimension if row.dimension in SUPPORTED_METRICS else ""


def _public_dimension(row, *, virtual=False):
    metric = _row_metric(row)
    if metric not in SUPPORTED_METRICS:
        return None
    parsed = _parse_params(getattr(row, "params", None))
    merged = _legacy_params(row, metric)
    merged.update(parsed)
    params = _normalize_params(metric, merged)
    label = (getattr(row, "label", None) or "").strip()
    return {
        "id": None if virtual else row.id,
        "code": row.dimension,
        "label": label or METRIC_LABELS[metric],
        "metric": metric,
        "weight": float(row.weight or 0),
        "params": params,
        "enabled": True if virtual else bool(row.enabled),
        "sort": int(getattr(row, "sort", 0) or 0),
    }


def _default_dimensions():
    rows = []
    for index, metric in enumerate(DIMENSIONS):
        rows.append({
            "id": None,
            "code": metric,
            "label": DIMENSION_LABELS[metric],
            "metric": metric,
            "weight": float(DEFAULT_WEIGHTS[metric]),
            "params": _default_params(metric),
            "enabled": True,
            "sort": index,
        })
    return rows


def _resolve_rows(dept_id):
    """取全局 +（可选）本部门的 health_rule_config 行，按维度去重（本部门优先）。"""
    from models import HealthRuleConfig

    try:
        query = HealthRuleConfig.query
        if dept_id is not None:
            query = query.filter(
                db.or_(HealthRuleConfig.dept_id == dept_id,
                       HealthRuleConfig.dept_id.is_(None)))
        else:
            query = query.filter(HealthRuleConfig.dept_id.is_(None))
        rows = query.all()
    except Exception:  # noqa: BLE001 —— 表未建/库不可用一律回退默认值
        # 查询失败会把事务标记为 aborted；回滚后再回退默认值，否则详情页
        # 后续的跟进/联系人查询会全部报 InFailedSqlTransaction。
        try:
            db.session.rollback()
        except Exception:
            pass
        return {}

    resolved = {}
    for row in rows:
        current = resolved.get(row.dimension)
        # 本部门行（dept_id 非空）优先于全局行
        if current is None or (row.dept_id is not None and current.dept_id is None):
            resolved[row.dimension] = row
    return resolved


def metric_options():
    """看板下拉使用的指标白名单（顺序固定，文案与评分口径同源）。"""
    return [
        {"code": metric, "label": METRIC_LABELS[metric], "hint": METRIC_HINTS[metric]}
        for metric in SUPPORTED_METRICS
    ]


def list_dimensions(dept_id=None, *, enabled_only=False):
    """列出维度规则。

    读库为空时返回四个虚拟默认维度（``id=None``，不写库）。管理员看板默认
    同时展示停用行；评分调用传 ``enabled_only=True``。
    """
    resolved = _resolve_rows(dept_id)
    dimensions = []
    for row in resolved.values():
        item = _public_dimension(row)
        if item is not None:
            dimensions.append(item)
    if not dimensions:
        dimensions = _default_dimensions()
    if enabled_only:
        dimensions = [item for item in dimensions if item["enabled"]]
    dimensions.sort(key=lambda item: (item["sort"], item["code"]))
    return dimensions


def _configured_rows():
    return HealthRuleConfig.query.filter(
        db.or_(
            HealthRuleConfig.metric.in_(SUPPORTED_METRICS),
            db.and_(
                HealthRuleConfig.metric.is_(None),
                HealthRuleConfig.dimension.in_(DIMENSIONS),
            ),
        )
    ).all()


def _global_configured_rows():
    return [row for row in _configured_rows() if row.dept_id is None]


def _ensure_dimensions_materialized(updated_by=None):
    """首次写配置时把虚拟四维一次性落库，防止只保存一行丢其余维度。"""
    if _global_configured_rows():
        return
    now = datetime.now()
    for index, metric in enumerate(DIMENSIONS):
        params = _normalize_params(metric)
        db.session.add(HealthRuleConfig(
            dept_id=None,
            dimension=metric,
            label=DIMENSION_LABELS[metric],
            metric=metric,
            params=json.dumps(params, ensure_ascii=False, sort_keys=True),
            enabled=True,
            sort=index,
            weight=DEFAULT_WEIGHTS[metric],
            updated_by=updated_by,
            created_at=now,
            updated_at=now,
        ))
    db.session.flush()


def health_config(dept_id=None):
    """解析当前启用维度和四级边界；本部门行覆盖全局同代码行。"""
    resolved = _resolve_rows(dept_id)
    dimensions = list_dimensions(dept_id, enabled_only=True)
    weights = {item["code"]: item["weight"] for item in dimensions}
    thresholds = {}
    stale_bands = DEFAULT_STALE_BANDS
    for item in dimensions:
        metric, params = item["metric"], item["params"]
        if metric == "followup_freq" and metric not in thresholds:
            thresholds[metric] = params["target"]
        elif metric == "deal" and metric not in thresholds:
            thresholds[metric] = params["window_days"]
        elif metric == "stale_days" and stale_bands == DEFAULT_STALE_BANDS:
            stale_bands = (
                params["full_days"], params["half_days"], params["zero_days"]
            )

    levels = DEFAULT_LEVELS
    level_row = resolved.get(LEVEL_DIMENSION)
    if level_row is not None:
        parsed = _parse_floats(level_row.level_boundary)
        if len(parsed) >= 3 and parsed[0] > parsed[1] > parsed[2]:
            levels = (parsed[0], parsed[1], parsed[2])

    return {
        "dimensions": dimensions,
        "weights": weights,
        "thresholds": thresholds,
        "stale_bands": stale_bands,
        "levels": levels,
    }


def snapshot():
    """兼容旧调用方/旧设置页的完整快照；新看板直接使用 ``health_config``。"""
    cfg = health_config()
    dimensions = []
    for item in cfg["dimensions"]:
        row = dict(item)
        row["key"] = item["code"]
        row["hint"] = METRIC_HINTS[item["metric"]]
        dimensions.append(row)
    return {
        "dimensions": dimensions,
        "weights": cfg["weights"],
        "thresholds": cfg["thresholds"],
        "stale_bands": cfg["stale_bands"],
        "levels": cfg["levels"],
        "level_labels": LEVEL_LABELS,
        # 维度顺序与默认值（设置页占位符用）
        "default_weights": DEFAULT_WEIGHTS,
        "default_thresholds": DEFAULT_THRESHOLDS,
        "default_stale_bands": DEFAULT_STALE_BANDS,
        "default_levels": DEFAULT_LEVELS,
    }


def _num(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _validate_label(label):
    text = (label or "").strip()
    if not text:
        raise ValueError("维度名称不能为空")
    if len(text) > 64:
        raise ValueError("维度名称最多 64 个字符")
    return text


def _validate_weight(weight):
    value = _num(weight)
    if value is None or not math.isfinite(value) or value < 0 or value > 100:
        raise ValueError("权重必须是 0～100 的数字")
    return value


def _row_for_identifier(identifier):
    text = str(identifier or "").strip()
    if not text:
        raise ValueError("缺少维度标识")
    row = None
    if text.isdigit():
        row = db.session.get(HealthRuleConfig, int(text))
    if row is None:
        row = HealthRuleConfig.query.filter_by(
            dept_id=None, dimension=text
        ).first()
    if row is None or _row_metric(row) not in SUPPORTED_METRICS:
        raise ValueError("维度不存在或不是评分维度")
    return row


def add_dimension(label, metric, weight, params, updated_by=None):
    """新增一条维度；返回落库行，事务提交由调用方负责。"""
    from utils.audit import write_log

    metric = (metric or "").strip()
    if metric not in SUPPORTED_METRICS:
        raise ValueError("指标必须是 followup_freq/stale_days/stage/deal 之一")
    label = _validate_label(label)
    weight = _validate_weight(weight)
    params = _normalize_params(metric, params, strict=True)
    _ensure_dimensions_materialized(updated_by)

    code = f"dim_{uuid.uuid4().hex[:16]}"
    while HealthRuleConfig.query.filter_by(
            dept_id=None, dimension=code).first() is not None:
        code = f"dim_{uuid.uuid4().hex[:16]}"
    max_sort = max(
        (int(row.sort or 0) for row in _global_configured_rows()), default=-1
    )
    now = datetime.now()
    row = HealthRuleConfig(
        dept_id=None,
        dimension=code,
        label=label,
        metric=metric,
        params=json.dumps(params, ensure_ascii=False, sort_keys=True),
        enabled=True,
        sort=max_sort + 1,
        weight=weight,
        updated_by=updated_by,
        created_at=now,
        updated_at=now,
    )
    db.session.add(row)
    db.session.flush()
    write_log(
        "新增健康度维度", "客户健康度", row.id,
        f"{label} / {metric} / 权重 {weight:g} / 参数 {params}",
    )
    return row


def update_dimension(identifier, label=None, metric=None, weight=None,
                     params=None, enabled=None, sort=None, updated_by=None):
    """修改维度。``identifier`` 支持数据库 ID 或稳定维度代码。"""
    from utils.audit import write_log

    _ensure_dimensions_materialized(updated_by)
    row = _row_for_identifier(identifier)
    old_metric = _row_metric(row)
    new_metric = old_metric if metric is None else (metric or "").strip()
    if new_metric not in SUPPORTED_METRICS:
        raise ValueError("指标必须是 followup_freq/stale_days/stage/deal 之一")
    new_label = row.label if label is None else _validate_label(label)
    new_weight = float(row.weight or 0) if weight is None else _validate_weight(weight)
    new_enabled = bool(row.enabled) if enabled is None else bool(enabled)
    new_sort = int(row.sort or 0) if sort is None else int(sort)

    if not new_enabled and row.enabled:
        other_enabled = any(
            other.id != row.id and bool(other.enabled)
            and _row_metric(other) in SUPPORTED_METRICS
            for other in _global_configured_rows()
        )
        if not other_enabled:
            raise ValueError("至少保留一个启用维度")

    if params is None:
        current_params = _public_dimension(row)["params"]
        if new_metric != old_metric:
            current_params = _default_params(new_metric)
    else:
        current_params = params
    new_params = _normalize_params(new_metric, current_params, strict=True)

    before = (
        row.label, _row_metric(row), float(row.weight or 0), row.params,
        bool(row.enabled), int(row.sort or 0),
    )
    row.label = new_label
    row.metric = new_metric
    row.weight = new_weight
    row.params = json.dumps(new_params, ensure_ascii=False, sort_keys=True)
    row.enabled = new_enabled
    row.sort = new_sort
    row.updated_by = updated_by
    row.updated_at = datetime.now()
    db.session.flush()
    after = (
        row.label, row.metric, new_weight, row.params, new_enabled, new_sort,
    )
    if before != after:
        write_log(
            "调整健康度维度", "客户健康度", row.id,
            f"{before} → {after}",
        )
    return row


def delete_dimension(identifier, updated_by=None):
    """删除维度；至少保留一个启用维度。"""
    from utils.audit import write_log

    _ensure_dimensions_materialized(updated_by)
    row = _row_for_identifier(identifier)
    if row.enabled:
        other_enabled = any(
            other.id != row.id and bool(other.enabled)
            and _row_metric(other) in SUPPORTED_METRICS
            for other in _global_configured_rows()
        )
        if not other_enabled:
            raise ValueError("至少保留一个启用维度")
    detail = (
        f"{row.label or row.dimension} / {_row_metric(row)} / "
        f"权重 {float(row.weight or 0):g}"
    )
    dimension_id = row.id
    db.session.delete(row)
    db.session.flush()
    write_log("删除健康度维度", "客户健康度", dimension_id, detail)
    return True


def save_health_config(values, updated_by=None):
    """兼容旧设置页的 ``health_*`` 提交，写入新维度参数结构。"""
    from utils.audit import write_log

    _ensure_dimensions_materialized(updated_by)
    now = datetime.now()

    def upsert(dimension, *, weight=None, threshold=None, boundary=None):
        row = HealthRuleConfig.query.filter(
            HealthRuleConfig.dept_id.is_(None),
            HealthRuleConfig.dimension == dimension,
        ).first()
        if row is None:
            row = HealthRuleConfig(
                dept_id=None,
                dimension=dimension,
                label=(
                    DIMENSION_LABELS.get(dimension, "分级边界")
                ),
                metric=dimension if dimension in SUPPORTED_METRICS else LEVEL_DIMENSION,
                enabled=dimension in SUPPORTED_METRICS,
                sort=(
                    DIMENSIONS.index(dimension)
                    if dimension in SUPPORTED_METRICS else 99
                ),
                weight=0,
                created_at=now,
            )
            db.session.add(row)
        if weight is not None:
            row.weight = weight
        if threshold is not None:
            row.threshold = threshold
        if boundary is not None:
            row.level_boundary = boundary
        row.updated_by = updated_by
        row.updated_at = now
        return row

    def update_params(metric, **values):
        row = HealthRuleConfig.query.filter(
            HealthRuleConfig.dept_id.is_(None),
            HealthRuleConfig.metric == metric,
        ).order_by(HealthRuleConfig.sort, HealthRuleConfig.id).first()
        if row is None:
            return
        params = _parse_params(row.params)
        params.update(values)
        row.params = json.dumps(
            _normalize_params(metric, params), ensure_ascii=False, sort_keys=True
        )
        row.updated_by = updated_by
        row.updated_at = now

    def take(key):
        if key not in values or values.get(key) is None:
            return None
        if str(values.get(key)).strip() == "":
            return None
        return _num(values.get(key))

    changed = []

    # 1. 四维度权重（允许 0～100，0 表示关闭该维度）
    weight_changes = {}
    for dim in DIMENSIONS:
        val = take(f"health_weight_{dim}")
        if val is not None and 0 <= val <= 100:
            upsert(dim, weight=val)
            weight_changes[DIMENSION_LABELS[dim]] = val
    if weight_changes:
        changed.append("权重 " + "、".join(
            f"{k}={v:g}" for k, v in weight_changes.items()))

    # 2. 跟进频次目标条数 / 成交窗口
    target = take("health_followup_target")
    if target is not None and target > 0:
        upsert("followup_freq", threshold=target)
        update_params("followup_freq", target=target)
        changed.append(f"跟进频次目标={target:g}")
    deal_window = take("health_deal_window_days")
    if deal_window is not None and deal_window > 0:
        upsert("deal", threshold=deal_window)
        update_params("deal", window_days=deal_window)
        changed.append(f"成交窗口={deal_window:g}")

    # 3. 停滞天数三段（须单调递增：满分 < 减半 < 归零）
    band_vals = [take("health_stale_full_days"), take("health_stale_half_days"),
                 take("health_stale_zero_days")]
    if any(v is not None for v in band_vals):
        cur = health_config()["stale_bands"]
        merged = [v if v is not None else cur[i] for i, v in enumerate(band_vals)]
        if merged[0] < merged[1] < merged[2]:
            upsert("stale_days", boundary=",".join(f"{v:g}" for v in merged))
            update_params(
                "stale_days", full_days=merged[0],
                half_days=merged[1], zero_days=merged[2],
            )
            changed.append("停滞三段=" + "/".join(f"{v:g}" for v in merged))

    # 4. 分级边界（健康 > 关注 > 预警）
    level_vals = [take("health_level_healthy"), take("health_level_attention"),
                  take("health_level_warning")]
    if any(v is not None for v in level_vals):
        cur = health_config()["levels"]
        merged = [v if v is not None else cur[i] for i, v in enumerate(level_vals)]
        if merged[0] > merged[1] > merged[2]:
            upsert(LEVEL_DIMENSION, boundary=",".join(f"{v:g}" for v in merged))
            changed.append("分级=" + "/".join(f"{v:g}" for v in merged))

    if changed:
        write_log("调整健康度参数", "客户健康度", None, "；".join(changed))
    return bool(changed)


# ---------------------------------------------------------------------------
# 进展时间
# ---------------------------------------------------------------------------

def last_followup_date(customer):
    """最近一次有效进展日期；优先用冗余列，缺失时从跟进记录实时算。"""
    if getattr(customer, "last_followup_date", None):
        return customer.last_followup_date
    rows = CustomerFollowup.query.filter_by(
        customer_id=customer.id, status="active"
    ).all()
    dates = [r.follow_date for r in rows if r.follow_date]
    return max(dates) if dates else None


def days_since_followup(customer, today=None):
    """距最近进展天数；从未有进展时返回 None（调用方按建档日另行处理）。"""
    today = today or date.today()
    last = last_followup_date(customer)
    if not last:
        return None
    return (today - last).days


def is_stale(customer, today=None):
    """是否进展停滞（超过阈值天数）。无进展记录按建档日算。"""
    today = today or date.today()
    days = days_since_followup(customer, today)
    if days is None:
        base = customer.created_at.date() if customer.created_at else today
        days = (today - base).days
    return days > crm_stale_days()


def refresh_last_followup(customer):
    """兼容包装（D71）：委托给 ``customer_service.refresh_last_followup_times``。

    该列（``last_followup_at``）的**唯一维护入口**是
    ``services.customer_service.refresh_last_followup_times``（新增/更正/作废进展
    三处调用点）。本函数原先只写旧列 ``last_followup_date``，与 §5.7「以进展记录
    最大时间为准」不一致；W5a 起已无调用方，保留原名只为不破坏潜在旧调用方，
    逻辑一律委托过去（改一处即可，不复制第二份口径）。
    """
    from services import customer_service

    return customer_service.refresh_last_followup_times(customer)


def stale_board(user):
    """进展看板：当前用户可见客户中，按停滞天数倒序返回。

    返回 [(customer, days, last_date, latest_note), ...]
    """
    from utils.customer_scope import visible_customer_query

    query = visible_customer_query(user)
    today = date.today()
    result = []
    for customer in query.all():
        days = days_since_followup(customer, today)
        if days is None:
            base = customer.created_at.date() if customer.created_at else today
            days = (today - base).days
        if days <= crm_stale_days():
            continue
        last = last_followup_date(customer)
        latest = CustomerFollowup.query.filter_by(
            customer_id=customer.id, status="active"
        ).order_by(CustomerFollowup.follow_date.desc()).first()
        result.append((customer, days, last, latest.content if latest else ""))
    result.sort(key=lambda row: row[1], reverse=True)
    return result


# ---------------------------------------------------------------------------
# 健康度评分（全部读配置）
# ---------------------------------------------------------------------------

def _freshness_score(days, weight, bands):
    """停滞天数维度：满分天数内满分 → 减半天数内线性减半 → 归零天数外计零。"""
    full_d, half_d, zero_d = bands
    if days <= full_d:
        return float(weight)
    if days <= half_d:
        span = (half_d - full_d) or 1
        return weight * (1.0 - 0.5 * (days - full_d) / span)
    if days <= zero_d:
        span = (zero_d - half_d) or 1
        return (weight / 2.0) * (1.0 - (days - half_d) / span)
    return 0.0


def _level_of(score, levels):
    healthy, attention, warning = levels
    if score >= healthy:
        return LEVEL_LABELS[0]
    if score >= attention:
        return LEVEL_LABELS[1]
    if score >= warning:
        return LEVEL_LABELS[2]
    return LEVEL_LABELS[3]


def health_score(customer, today=None, config=None):
    """按启用维度逐条评分并加权，返回 0～100 总分和四级等级。"""
    today = today or date.today()
    cfg = config or health_config(getattr(customer, "dept_id", None))
    days = days_since_followup(customer, today)
    if days is None:
        base = customer.created_at.date() if customer.created_at else today
        days = (today - base).days
    last_deal = getattr(customer, "last_deal_date", None)
    current_stage = (getattr(customer, "stage", None) or "").strip()
    recent_by_window = {}
    total = 0.0

    for dimension in cfg["dimensions"]:
        metric = dimension["metric"]
        weight = float(dimension["weight"])
        params = dimension["params"]

        if metric == "followup_freq":
            window = int(params["window_days"])
            if window not in recent_by_window:
                recent_by_window[window] = CustomerFollowup.query.filter(
                    CustomerFollowup.customer_id == customer.id,
                    CustomerFollowup.status == "active",
                    CustomerFollowup.follow_date >= today - timedelta(days=window),
                ).count()
            target = float(params["target"])
            total += weight * min(
                1.0, recent_by_window[window] / target
            ) if target > 0 else 0.0
        elif metric == "stale_days":
            bands = (
                params["full_days"], params["half_days"], params["zero_days"]
            )
            total += _freshness_score(days, weight, bands)
        elif metric == "stage":
            total += weight * STAGE_FACTORS.get(current_stage, 0.0)
        elif metric == "deal":
            window = float(params["window_days"])
            if current_stage == STAGE_DEAL or (
                    last_deal and (today - last_deal).days <= window):
                total += weight

    score = int(round(min(100.0, max(0.0, total))))
    return score, _level_of(score, cfg["levels"])


def advice(customer, today=None):
    """基于规则结果生成维护建议（人话），不编造数据。"""
    score, level = health_score(customer, today)
    days = days_since_followup(customer, today)
    if days is None:
        today = today or date.today()
        base = customer.created_at.date() if customer.created_at else today
        days = (today - base).days
    if level == LEVEL_LABELS[3]:
        text = f"已 {days} 天无进展，建议本周电话回访并补录进展，或考虑移交/释放。"
    elif level == LEVEL_LABELS[2]:
        text = f"已 {days} 天无进展，建议安排一次拜访并更新跟进记录。"
    elif level == LEVEL_LABELS[1]:
        text = f"最近进展在 {days} 天前，建议跟进一次以维持热度。"
    else:
        text = "客户维护状态良好，保持现有跟进节奏。"
    return {"score": score, "level": level, "days": days, "advice": text}
