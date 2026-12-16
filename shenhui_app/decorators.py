"""模块级权限校验：角色 × 模块 × 动作，超级管理员直通。"""
from functools import wraps

from flask import abort
from flask_login import current_user

from config import SUPER_ADMIN


def module_permission(module, action="view"):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not current_user.is_authenticated:
                abort(401)
            if not current_user.has_permission(module, action):
                abort(403)
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def require_roles(*names):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not current_user.is_authenticated:
                abort(401)
            if current_user.role and current_user.role.name in names:
                return fn(*args, **kwargs)
            abort(403)

        return wrapper

    return decorator


def is_super_admin():
    # 2026-12-16 评审修复：超管身份只认**生效角色**（user_roles 启用未过期），
    # 临时授予的超管过期后立即失效，不因主角色名残留而放行。
    return bool(
        current_user.is_authenticated
        and current_user.has_effective_role(SUPER_ADMIN)
    )


def is_master_data_admin():
    """基础字典/自定义字段维护资格：超管，或被授权的管理员。

    授权点 ``admin.master_data`` 只能由超管下发/收回；普通业务人员即使能进
    字段列表页（使用字段），也改不了定义。这里做成本地导入，避免 decorators
    在应用启动早期与 models/context_factory 形成循环依赖。
    """
    if is_super_admin():
        return True
    if not current_user.is_authenticated:
        return False
    from domain.context import PermissionCode
    from utils.context_factory import build_permission_context

    return build_permission_context(current_user).has_grant(
        PermissionCode.ADMIN_MASTER_DATA
    )
