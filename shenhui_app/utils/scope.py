"""部门数据范围：超级管理员看全部；其余看本部门或本人负责的记录。

列表用 apply_scope 过滤；详情/编辑/下载用 get_scoped_or_404 做同一套校验，
避免"列表看不到、改 URL 却能打开"的越权。
"""
from flask import abort
from flask_login import current_user

from config import SUPER_ADMIN
from extensions import db


def apply_scope(query, model):
    if not current_user.is_authenticated:
        return query.filter(False)
    if current_user.role and current_user.role.name == SUPER_ADMIN:
        return query
    conditions = []
    if hasattr(model, "dept_id") and current_user.dept_id:
        conditions.append(model.dept_id == current_user.dept_id)
    if hasattr(model, "owner_id"):
        conditions.append(model.owner_id == current_user.id)
    if not conditions:
        return query
    from sqlalchemy import or_

    return query.filter(or_(*conditions))


def in_scope(obj):
    """判断单个对象是否在当前用户可见范围内。"""
    if not current_user.is_authenticated:
        return False
    if current_user.role and current_user.role.name == SUPER_ADMIN:
        return True
    model = type(obj)
    if hasattr(model, "dept_id") and current_user.dept_id and obj.dept_id == current_user.dept_id:
        return True
    if hasattr(model, "owner_id") and obj.owner_id == current_user.id:
        return True
    return False


def get_scoped_or_404(model, obj_id):
    """取对象并校验数据范围；越权返回 403，不存在返回 404。"""
    obj = db.session.get(model, obj_id)
    if obj is None:
        abort(404)
    if not in_scope(obj):
        abort(403)
    return obj
