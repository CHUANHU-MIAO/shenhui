"""人员姓名快照：业务记录保存姓名，账号删除后历史仍可追溯。"""
from flask_login import current_user

from extensions import db
from models import User


def user_name(user_id=None, fallback=""):
    """取姓名：显式传入用户则取其姓名，否则用当前登录人。"""
    if user_id is None:
        if current_user.is_authenticated:
            return current_user.real_name or current_user.username
        return fallback
    user = db.session.get(User, user_id)
    if user:
        return user.real_name or user.username
    return fallback


def display_name(name_snapshot, owner_id=None, owner=None):
    """展示用：优先姓名快照，其次关联对象，最后兜底。"""
    if name_snapshot:
        return name_snapshot
    if owner is not None:
        return owner.real_name or owner.username
    if owner_id:
        return user_name(owner_id, "—")
    return "—"
