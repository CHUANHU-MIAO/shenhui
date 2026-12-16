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
