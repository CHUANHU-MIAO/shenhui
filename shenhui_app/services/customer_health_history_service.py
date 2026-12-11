"""客户健康度每日历史快照与趋势查询。

每次任务按客户当前部门配置计算健康度，并以 ``(customer_id, calc_date)``
为幂等键写入 PostgreSQL。同日重跑覆盖当天分数、配置和逐维明细；历史日期
行只读。配置只影响生成快照时的口径，不回写既有历史。
"""
from datetime import date, datetime, timedelta
import json

from sqlalchemy.dialects.postgresql import insert as pg_insert

from domain.customer import STAGE_DEAL
from extensions import db
from models import Customer, CustomerFollowup, CustomerHealthScore
from services import customer_health_service as health


BATCH_SIZE = 250


def _customer_id(customer):
    if customer is None:
        raise ValueError("客户不能为空")
    value = customer if isinstance(customer, int) else getattr(customer, "id", None)
    if value is None:
        raise ValueError("客户尚未保存，无法查询健康度历史")
    return int(value)


def _json_dump(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _dimension_scores(customer, day, config):
    """按与当前健康度算法相同的口径计算逐维得分快照。"""
    days = health.days_since_followup(customer, day)
    if days is None:
        base = customer.created_at.date() if customer.created_at else day
        days = (day - base).days
    last_deal = getattr(customer, "last_deal_date", None)
    current_stage = (getattr(customer, "stage", None) or "").strip()
    recent_by_window = {}
    rows = []

    for dimension in config["dimensions"]:
        metric = dimension["metric"]
        weight = float(dimension["weight"])
        params = dimension["params"]
        value = 0.0

        if metric == "followup_freq":
            window = int(params["window_days"])
            if window not in recent_by_window:
                recent_by_window[window] = CustomerFollowup.query.filter(
                    CustomerFollowup.customer_id == customer.id,
                    CustomerFollowup.status == "active",
                    CustomerFollowup.follow_date >= day - timedelta(days=window),
                ).count()
            target = float(params["target"])
            if target > 0:
                value = weight * min(1.0, recent_by_window[window] / target)
        elif metric == "stale_days":
            bands = (
                params["full_days"], params["half_days"], params["zero_days"]
            )
            value = health._freshness_score(days, weight, bands)
        elif metric == "stage":
            value = weight * health.STAGE_FACTORS.get(current_stage, 0.0)
        elif metric == "deal":
            window = float(params["window_days"])
            if current_stage == STAGE_DEAL or (
                    last_deal and (day - last_deal).days <= window):
                value = weight

        rows.append({
            "code": dimension["code"],
            "label": dimension["label"],
            "metric": metric,
            "weight": round(weight, 2),
            "params": params,
            "score": round(value, 2),
        })
    return rows


def snapshot_day(day=None, actor=None):
    """为所有未删除客户写入指定自然日的健康度快照。

    ``actor`` 预留给定时任务/运维调用方传递审计身份；快照表本身不冗余保存
    操作人，任务级审计写入 ``op_logs``。返回扫描、成功、失败及失败明细，
    单个客户的异常不会阻断其余客户。
    """
    del actor
    target_day = day or date.today()
    if isinstance(target_day, datetime):
        target_day = target_day.date()
    if not isinstance(target_day, date):
        raise ValueError("day 必须是 date 或 YYYY-MM-DD")

    stats = {
        "day": target_day,
        "scanned": 0,
        "succeeded": 0,
        "failed": 0,
        "failures": [],
    }
    config_cache = {}
    last_id = 0
    calculated_at = datetime.now()

    while True:
        ids = [
            row[0] for row in (
                db.session.query(Customer.id)
                .filter(
                    Customer.is_deleted.is_(False),
                    Customer.id > last_id,
                )
                .order_by(Customer.id)
                .limit(BATCH_SIZE)
                .all()
            )
        ]
        if not ids:
            break
        for customer_id in ids:
            stats["scanned"] += 1
            try:
                with db.session.begin_nested():
                    customer = db.session.get(Customer, customer_id)
                    if customer is None or customer.is_deleted:
                        continue
                    dept_id = customer.dept_id
                    if dept_id not in config_cache:
                        config_cache[dept_id] = health.health_config(dept_id)
                    config = config_cache[dept_id]
                    score, level = health.health_score(
                        customer, today=target_day, config=config
                    )
                    dimensions = _dimension_scores(customer, target_day, config)
                    values = {
                        "customer_id": customer.id,
                        "score": score,
                        "level": level,
                        "dimensions_json": _json_dump(dimensions),
                        "config_json": _json_dump(config),
                        "calc_date": target_day,
                        "calculated_at": calculated_at,
                    }
                    statement = pg_insert(CustomerHealthScore).values(**values)
                    statement = statement.on_conflict_do_update(
                        index_elements=["customer_id", "calc_date"],
                        set_={
                            "score": statement.excluded.score,
                            "level": statement.excluded.level,
                            "dimensions_json":
                                statement.excluded.dimensions_json,
                            "config_json": statement.excluded.config_json,
                            "calculated_at": statement.excluded.calculated_at,
                        },
                    )
                    db.session.execute(statement)
            except Exception as exc:  # noqa: BLE001 - 单客户失败需继续批跑
                stats["failed"] += 1
                stats["failures"].append({
                    "customer_id": customer_id,
                    "error": f"{type(exc).__name__}: {exc}",
                })
            else:
                stats["succeeded"] += 1
        last_id = ids[-1]

    db.session.commit()
    return stats


def history_for(customer, days=30):
    """返回最近 ``days`` 个自然日的快照，按日期倒序。"""
    customer_id = _customer_id(customer)
    window = max(1, int(days))
    cutoff = date.today() - timedelta(days=window - 1)
    rows = (
        CustomerHealthScore.query
        .filter(
            CustomerHealthScore.customer_id == customer_id,
            CustomerHealthScore.calc_date >= cutoff,
        )
        .order_by(
            CustomerHealthScore.calc_date.desc(),
            CustomerHealthScore.id.desc(),
        )
        .all()
    )
    return [
        {
            "calc_date": row.calc_date,
            "score": row.score,
            "level": row.level,
            "calculated_at": row.calculated_at,
        }
        for row in rows
    ]


def trend_for(customer, days=30):
    """返回模板使用的轻量升序序列：``date / score / level``。"""
    rows = history_for(customer, days=days)
    rows.reverse()
    return [
        {
            "date": row["calc_date"],
            "score": row["score"],
            "level": row["level"],
        }
        for row in rows
    ]
