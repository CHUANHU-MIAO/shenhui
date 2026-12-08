"""部门数据范围：超级管理员与总经理看全部；其余看本部门或本人负责的记录。

V1.3 权限矩阵（表 3-2 / §3.1.3）：
- 系统管理员：全部数据（2026-12-08 客户裁定：**参与业务、拥有最高权限、不受部门
  限制**，含删除客户；V1.3 §3.4 对系统管理员职责的限定按该裁定收口）；
- **总经理：全部销售部门的数据，不受本部门限制**；
- 部门经理：本部门；
- 员工：本人主负责 + 本人协办。

2026-12-06 修正（D94）：此前只对超管放行，总经理被当成"本部门员工"处理，
导致总经理在走 `apply_scope` / `in_scope` 的入口（全局搜索、首页统计、
附件下载、离职交接等）看不到其它部门的记录 —— 与"总经理没有部门限制"冲突。

列表用 apply_scope 过滤；详情/编辑/下载用 get_scoped_or_404 做同一套校验，
避免"列表看不到、改 URL 却能打开"的越权。
"""
from flask import abort
from flask_login import current_user

from config import GENERAL_MANAGER, SUPER_ADMIN
from extensions import db


def _unrestricted():
    """当前登录人是否不受部门/归属限制（超管、总经理）。"""
    if not current_user.is_authenticated:
        return False
    name = getattr(getattr(current_user, "role", None), "name", None)
    return name in (SUPER_ADMIN, GENERAL_MANAGER)


def apply_scope(query, model):
    if not current_user.is_authenticated:
        return query.filter(False)
    if _unrestricted():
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
    if _unrestricted():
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
