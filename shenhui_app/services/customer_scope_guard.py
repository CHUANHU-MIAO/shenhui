"""客户编辑范围守卫（2026-12-16 复审 P0-3 配套）。

供应商双身份链路（ensure_customer / sync_to_customer）此前绕过
``customer.edit`` 与客户数据范围；本模块提供统一的"这个账号能不能编辑
这个客户主数据"判定，供非客户蓝图的调用方使用。
"""
from __future__ import annotations

from flask_login import current_user

from utils.context_factory import build_permission_context
from utils.customer_scope import can_edit_customer


def can_edit_customer_record(actor, customer) -> bool:
    """actor（可空则取 current_user）是否可编辑该客户主数据。

    - actor 为 None 且无登录上下文 → False（系统路径不应直写客户主数据）；
    - 有登录上下文 → ``utils.customer_scope.can_edit_customer`` 统一口径
      （主负责 / 本部门经理 / 总经理 / 超管；协办不可；公共池受限）。
    """
    user = actor if actor is not None else (
        current_user if current_user else None)
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    try:
        if not user.has_permission("customer", "edit"):
            return False
        ctx = build_permission_context(user)
        return bool(can_edit_customer(customer, ctx))
    except Exception:
        return False
