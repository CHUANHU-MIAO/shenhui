"""客户 360° 历程聚合。

本模块只读数据库，把客户主档、阶段、跟进、认领、归属流转、释放申请与
关键操作日志统一成同一时间线。单个来源缺失或查询失败时跳过该来源，不影响
详情页其余内容。
"""
from __future__ import annotations

from datetime import date, datetime, time
from typing import Any, Callable, Iterable

from flask import current_app, has_app_context
from sqlalchemy import func, inspect
from sqlalchemy.exc import SQLAlchemyError

from domain import customer_pool as pool_rules
from extensions import db
from models import (
    CustomerClaim,
    CustomerFollowup,
    CustomerReleaseRequest,
    CustomerStageHistory,
    CustomerTransfer,
    OpLog,
    User,
)


TYPE_CREATED = "created"
TYPE_STAGE = "stage"
TYPE_FOLLOWUP = "followup"
TYPE_CLAIM = "claim"
TYPE_TRANSFER = "transfer"
TYPE_RELEASE = "release"
TYPE_LOCK = "lock"
TYPE_UNLOCK = "unlock"
TYPE_RELEASE_REQUEST = "release_request"
TYPE_AUDIT = "audit"

DEFAULT_LIMIT = 100

_CLAIM_TITLES = {
    "pending": "认领申请",
    "approved": "认领已通过",
    "rejected": "认领已驳回",
}
_RELEASE_REQUEST_TITLES = {
    "pending": "释放申请待审批",
    "approved": "释放申请已通过",
    "rejected": "释放申请已驳回",
}
_TRANSFER_TITLES = {
    "transfer": "客户移交",
    "release": "客户释放",
    "lock": "客户锁定",
    "unlock": "客户解锁",
}
_TRANSFER_TYPES = {
    "transfer": TYPE_TRANSFER,
    "release": TYPE_RELEASE,
    "lock": TYPE_LOCK,
    "unlock": TYPE_UNLOCK,
}
_AUDIT_DISPLAY_TITLES = {
    "添加协办人": "协作成员增加",
    "添加协办人（离职联动）": "协作成员增加（离职联动）",
    "解除协办人": "协作成员解除",
    "解除协办人（离职联动）": "协作成员解除（离职联动）",
}


def _as_datetime(value: Any) -> datetime | None:
    """把数据库里可能为 date/datetime/ISO 字符串的值统一成 datetime。"""
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    if isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    return None


def _actor_name(*candidates: Any) -> str:
    for candidate in candidates:
        if candidate is None:
            continue
        if isinstance(candidate, str):
            text = candidate.strip()
            if text:
                return text
            continue
        real_name = getattr(candidate, "real_name", None)
        if real_name:
            return str(real_name)
        username = getattr(candidate, "username", None)
        if username:
            return str(username)
    return "系统"


def _reason_label(code: str | None, dictionary: dict[str, str]) -> str:
    if not code:
        return ""
    normalized = str(code).strip().upper()
    return dictionary.get(normalized, str(code))


def _make_event(
    at: Any,
    event_type: str,
    title: str,
    detail: str = "",
    actor: Any = None,
) -> dict[str, Any] | None:
    occurred_at = _as_datetime(at)
    if occurred_at is None:
        return None
    return {
        "at": occurred_at,
        "type": event_type,
        "title": str(title or "").strip() or "客户动态",
        "detail": str(detail or "").strip(),
        "actor": _actor_name(actor),
    }


def _user_by_id(user_id: int | None) -> User | None:
    if not user_id:
        return None
    return db.session.get(User, user_id)


def _available_tables(names: Iterable[str]) -> set[str]:
    """返回当前库真实存在的来源表，缺表的来源直接跳过。"""
    try:
        tables = set(inspect(db.engine).get_table_names())
    except Exception:
        # 某些只读适配器不提供反射；此时仍给查询一次机会，由单个来源的
        # 异常隔离负责兜底。
        return set(names)
    return set(names).intersection(tables)


def _collect(
    label: str,
    loader: Callable[[], Iterable[dict[str, Any] | None]],
) -> list[dict[str, Any]]:
    try:
        return [item for item in loader() if item is not None]
    except SQLAlchemyError as exc:
        # 单个来源失败会把当前事务标记为 aborted；必须回滚，否则后续
        # 详情页查询（跟进、联系人等）全部报 InFailedSqlTransaction。
        try:
            db.session.rollback()
        except Exception:
            pass
        if has_app_context():
            current_app.logger.warning("客户历程来源 %s 读取失败，已跳过：%s", label, exc)
        return []
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        if has_app_context():
            current_app.logger.warning("客户历程来源 %s 数据不完整，已跳过：%s", label, exc)
        return []


def _created_events(customer, limit: int) -> Iterable[dict[str, Any] | None]:
    creator = getattr(customer, "creator", None) or _user_by_id(
        getattr(customer, "created_by_id", None)
    )
    yield _make_event(
        getattr(customer, "created_at", None),
        TYPE_CREATED,
        "客户建档",
        f"客户编号 {getattr(customer, 'customer_no', '') or '—'}",
        creator,
    )


def _stage_events(customer, limit: int) -> Iterable[dict[str, Any] | None]:
    rows = (
        CustomerStageHistory.query
        .filter(CustomerStageHistory.customer_id == customer.id)
        .order_by(
            CustomerStageHistory.created_at.desc(),
            CustomerStageHistory.id.desc(),
        )
        .limit(limit)
        .all()
    )
    for row in rows:
        detail_parts = []
        if row.reason:
            detail_parts.append(f"原因：{row.reason}")
        if row.source:
            detail_parts.append(f"来源：{row.source}")
        yield _make_event(
            row.created_at,
            TYPE_STAGE,
            f"阶段变更 · {row.from_stage or '—'} → {row.to_stage}",
            "；".join(detail_parts),
            row.operator_name or row.operator,
        )


def _followup_events(customer, limit: int) -> Iterable[dict[str, Any] | None]:
    rows = (
        CustomerFollowup.query
        .filter(
            CustomerFollowup.customer_id == customer.id,
            CustomerFollowup.status == "active",
        )
        .order_by(
            CustomerFollowup.created_at.desc(),
            CustomerFollowup.id.desc(),
        )
        .limit(limit)
        .all()
    )
    for row in rows:
        detail_parts = []
        if row.content:
            detail_parts.append(row.content.strip())
        next_at = row.next_at or row.next_date
        if next_at:
            detail_parts.append(f"下次跟进：{next_at}")
        if row.corrected_from:
            detail_parts.append(f"更正自记录 #{row.corrected_from}")
        actor = row.user or row.owner or row.owner_name
        yield _make_event(
            row.created_at or row.follow_date,
            TYPE_FOLLOWUP,
            "跟进记录",
            "；".join(detail_parts),
            actor,
        )


def _claim_events(customer, limit: int) -> Iterable[dict[str, Any] | None]:
    rows = (
        CustomerClaim.query
        .filter(CustomerClaim.customer_id == customer.id)
        .order_by(
            func.coalesce(
                CustomerClaim.approved_at,
                CustomerClaim.submitted_at,
            ).desc(),
            CustomerClaim.id.desc(),
        )
        .limit(limit)
        .all()
    )
    for row in rows:
        status = (row.status or "pending").strip().lower()
        actor = row.approver if status != "pending" else row.claimant
        title = _CLAIM_TITLES.get(status, f"认领申请 · {status or 'unknown'}")
        detail_parts = []
        if row.claimant_name:
            detail_parts.append(f"申请人：{row.claimant_name}")
        if row.opinion:
            detail_parts.append(f"审批意见：{row.opinion}")
        yield _make_event(
            row.approved_at if status != "pending" else row.submitted_at,
            TYPE_CLAIM,
            title,
            "；".join(detail_parts),
            actor,
        )


def _transfer_events(customer, limit: int) -> Iterable[dict[str, Any] | None]:
    rows = (
        CustomerTransfer.query
        .filter(
            CustomerTransfer.customer_id == customer.id,
            CustomerTransfer.action.in_(tuple(_TRANSFER_TITLES)),
        )
        .order_by(
            CustomerTransfer.created_at.desc(),
            CustomerTransfer.id.desc(),
        )
        .limit(limit)
        .all()
    )
    for row in rows:
        action = (row.action or "").strip().lower()
        detail_parts = []
        if action == "transfer":
            detail_parts.append(
                f"{row.from_user_name or '—'} → {row.to_user_name or '—'}"
            )
            reason = _reason_label(row.reason, pool_rules.TRANSFER_REASONS)
        elif action == "release":
            reason = pool_rules.release_reason_label(row.reason) if row.reason else ""
        else:
            reason = _reason_label(row.reason, pool_rules.LOCK_REASONS)
        if reason:
            detail_parts.append(f"原因：{reason}")
        if row.note:
            detail_parts.append(row.note.strip())
        yield _make_event(
            row.created_at,
            _TRANSFER_TYPES[action],
            _TRANSFER_TITLES[action],
            "；".join(part for part in detail_parts if part),
            row.operator_name or row.operator_id,
        )


def _release_request_events(customer, limit: int) -> Iterable[dict[str, Any] | None]:
    rows = (
        CustomerReleaseRequest.query
        .filter(CustomerReleaseRequest.customer_id == customer.id)
        .order_by(
            func.coalesce(
                CustomerReleaseRequest.decided_at,
                CustomerReleaseRequest.created_at,
            ).desc(),
            CustomerReleaseRequest.id.desc(),
        )
        .limit(limit)
        .all()
    )
    for row in rows:
        reason = pool_rules.release_reason_label(row.reason_code)
        submit_parts = [f"原因：{reason}"]
        if row.note:
            submit_parts.append(row.note.strip())
        yield _make_event(
            row.created_at,
            TYPE_RELEASE_REQUEST,
            "提交释放申请",
            "；".join(submit_parts),
            row.applicant,
        )

        status = (row.status or "pending").strip().lower()
        if status == "pending" or row.decided_at is None:
            continue
        decision_parts = []
        if row.opinion:
            decision_parts.append(f"审批意见：{row.opinion}")
        yield _make_event(
            row.decided_at,
            TYPE_RELEASE_REQUEST,
            _RELEASE_REQUEST_TITLES.get(
                status, f"释放申请 · {status or 'unknown'}"
            ),
            "；".join(decision_parts),
            row.approver,
        )


def _audit_events(customer, limit: int) -> Iterable[dict[str, Any] | None]:
    object_ids = {str(customer.id)}
    customer_no = (getattr(customer, "customer_no", None) or "").strip()
    if customer_no:
        object_ids.add(customer_no)
    rows = (
        OpLog.query
        .filter(
            OpLog.object_type.in_(("客户", "customer")),
            OpLog.object_id.in_(tuple(object_ids)),
        )
        .order_by(OpLog.created_at.desc(), OpLog.id.desc())
        .limit(limit)
        .all()
    )
    for row in rows:
        action = (row.action or "").strip()
        detail_parts = []
        # 客户关联日志的 detail 里带对方客户编号/名称，属于对方档案；
        # 在本客户页面只保留“有关联变更”，具体信息去关联客户区看。
        if "关联" in action:
            detail_parts.append("关联关系已变更（详见关联客户区）")
        else:
            if row.detail:
                detail_parts.append(row.detail.strip())
        if row.result and row.result != "成功":
            detail_parts.append(f"结果：{row.result}")
        display_title = _AUDIT_DISPLAY_TITLES.get(action, action or "关键操作")
        yield _make_event(
            row.created_at,
            TYPE_AUDIT,
            display_title,
            "；".join(detail_parts),
            row.operator,
        )


def timeline_for(customer, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    """返回客户历程，按时间倒序排列。

    返回项固定包含 ``at/type/title/detail/actor``。函数不执行 add/flush/commit，
    也不会因为某一个来源缺数据而中断其它来源。
    """
    if customer is None or getattr(customer, "id", None) is None:
        return []
    try:
        safe_limit = max(1, int(limit))
    except (TypeError, ValueError):
        safe_limit = DEFAULT_LIMIT

    sources = (
        ("created", "customers", _created_events),
        ("stage", "customer_stage_history", _stage_events),
        ("followup", "customer_followups", _followup_events),
        ("claim", "customer_claims", _claim_events),
        ("transfer", "customer_transfers", _transfer_events),
        ("release_request", "customer_release_requests", _release_request_events),
        ("audit", "op_logs", _audit_events),
    )
    available = _available_tables(table for _, table, _ in sources)
    events: list[dict[str, Any]] = []
    for label, table, loader in sources:
        if table not in available:
            continue
        events.extend(_collect(label, lambda: loader(customer, safe_limit)))

    events.sort(
        key=lambda item: (
            item["at"],
            item["type"],
            item["title"],
            item["detail"],
            item["actor"],
        ),
        reverse=True,
    )
    return events[:safe_limit]
