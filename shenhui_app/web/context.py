"""模板上下文：全局注入的字典、配置、状态标签等。

从 app.py 的 context_processor 拆出（阶段 1）。规则类判断（如状态流转选项）
后续在阶段 3 集中到 domain 层，这里只做表现层映射。
"""
from datetime import date

from config import (
    MODULE_KEYS, MODULE_LABELS, ACTION_KEYS, ACTION_LABELS,
    DICT_CATEGORIES, CATEGORY_DEFAULT, CONTRACT_TYPES, CUSTOMER_TYPES,
    module_enabled, crm_enabled,
)
from models import DictItem, LEVEL_LABELS


def crm_role_of():
    """CRM 业务身份，供导航按角色显隐（不用于授权判定）。"""
    from utils.customer_scope import role_of
    from flask_login import current_user
    return role_of(current_user)

STATUS_LABELS = {
    "pending": "待签署", "active": "履行中",
    "archived": "已归档", "terminated": "已终止",
}


def inject_common():
    from flask import current_app

    def contract_status_options(current):
        # 唯一真相在领域层状态机（阶段 3），表现层只做选项映射
        from domain.contract import ALLOWED_TRANSITIONS, STATUS_LABELS
        allowed = ALLOWED_TRANSITIONS.get(current, [])
        return [(s, STATUS_LABELS[s]) for s in allowed]

    def previewable(filename):
        ext = (filename or "").rsplit(".", 1)[-1].lower()
        return ext in {"pdf", "jpg", "jpeg", "png", "gif", "bmp", "txt"}

    def dict_options(category):
        """从数据库实时读取启用的字典项，返回 [(value, label), ...]。"""
        try:
            rows = DictItem.query.filter_by(category=category, status="启用").order_by(
                DictItem.sort, DictItem.id
            ).all()
        except Exception:
            return []
        return [(r.value, r.label) for r in rows]

    return {
        "contract_status_options": contract_status_options,
        "previewable": previewable,
        "dict_options": dict_options,
        # 模板里用它隐藏交付时关掉的入口（含不在权限矩阵里的 file_library / assistant）
        "module_enabled": module_enabled,
        "crm_enabled": crm_enabled,
        "crm_role_of": crm_role_of,
        "MODULE_KEYS": MODULE_KEYS,
        "MODULE_LABELS": MODULE_LABELS,
        "ACTION_KEYS": ACTION_KEYS,
        "ACTION_LABELS": ACTION_LABELS,
        "DICT_CATEGORIES": DICT_CATEGORIES,
        "CATEGORY_DEFAULT": CATEGORY_DEFAULT,
        "CONTRACT_TYPES": CONTRACT_TYPES,
        "CUSTOMER_TYPES": CUSTOMER_TYPES,
        "LEVEL_LABELS": LEVEL_LABELS,
        "STATUS_LABELS": STATUS_LABELS,
        "today": date.today(),
    }
